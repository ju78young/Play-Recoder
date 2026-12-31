"""프로그램 출력 — ProgramOut(PGM SDI)·ProgramFeed(PVW/브라우저 미리보기)·MonitorOut(모니터 SDI)·PassthroughOut(패스스루)·ProgramOutputs(출력 묶음·워치독·자동 재시도)와 미리보기 인코더 선택 헬퍼 (v2.4.2 #20: server.py 에서 분리).

실시간 상태(_ENCODER_NAMES·_PREVIEW_ENCODER_CHOICE·PROGRAM·PROGRAM_OUT·PVW_OUT·MONITOR·
PASSTHROUGH_OUT·PROGRAM_OUTPUTS·_hardware_locks 등)는 server.py 에 남아 있고, 이 모듈은
``S.<이름>`` 으로 호출 시점에 읽고 쓴다. PROGRAM_OUT/PVW_OUT/MONITOR/PASSTHROUGH_OUT/
PROGRAM_OUTPUTS 싱글턴은 server.py 가 만든다.
"""
from ._server_ns import S
class ProgramOut:
    """SDI 출력 하나(1번 PGM). 세션 내내 살아 있는 ffmpeg 하나.

    영상은 stdin 파이프(uyvy422 4,147,200바이트/프레임), 소리는 로컬 TCP로
    받는다. 클립 전환은 프레임을 만드는 쪽만 바꾸는 일이라 이 프로세스는
    건드리지 않는다 → 전환 때 신호가 끊기지 않는다.
    """

    def __init__(self, bus=None, label="PGM", port_key="port_pgm_out",
                 silent=False, owner=None):
        self.proc = None
        self.device = ""
        self.error = ""
        self.label = label          # PGM / PVW (화면·메시지에 쓰는 이름)
        self.port_key = port_key     # 설정 키 (port_pgm_out / port_pvw_out)
        self.silent = silent         # True면 소리를 무음으로 내보낸다 (PVW)
        # v2.4.1: 실장비 자원 잠금( HardwareLockManager )·OutputOwnership 연결
        self.role = "pvw_out" if str(label).upper() == "PVW" else "pgm_out"
        self.direction = "out"
        self.owner = (str(owner) if owner else
                      ("preview" if self.role == "pvw_out" else "playout"))
        self.priority = (S.PRIORITY_MONITORING if self.role == "pvw_out"
                         else S.PRIORITY_PGM)
        self.engine_id = ("preview_engine" if self.role == "pvw_out"
                          else "playout")
        self.lock_ttl = None        # 출력은 정지·오류 정리 때 토큰으로 해제
        self._lock_resource = ""
        self._lock_lease = None
        self._owned_channels = []
        self.last_lock_conflict = None
        self.bus = bus if bus is not None else S.PROGRAM.bus
        self.written = 0
        self._pair_state = {}
        self.audio_sent = 0
        self.dropped = 0
        self.started_at = 0.0
        self.std = S.program_standard()
        self.lock = S.threading.Lock()
        # start/stop이 서로 겹치면 한쪽이 방금 연 소리 포트를 다른 쪽이 닫아
        # ffmpeg가 'Connection refused'로 죽는다(실제 로그로 확인). 한 번에
        # 하나만 진행하게 직렬화한다.
        self._io_lock = S.threading.RLock()
        # 소리는 영상과 1:1로 보낸다. 큐가 400(약 13초)이면 밀렸을 때 소리가
        # 몇 초씩 뒤로 처지므로 짧게 잡고, 넘치면 가장 오래된 것을 버린다.
        self._audio_q = S.queue.Queue(maxsize=12)
        # 영상 쓰기는 이 큐를 통해서만 한다 (소리와 분리해 교착을 막는다)
        self._frame_q = S.queue.Queue(maxsize=4)
        self.writer_thread = None
        self._audio_srv = None
        self._audio_conn = None
        self._audio_conns = []
        self.audio_port = 0
        self._run = False
        self._starting = False
        self.feed_thread = None
        # 재연결 상태와 프레임 지연 계측 (v2.2.7 안정성: 상태 복구·성능 측정)
        self.reconnecting = False
        self.restarts = 0
        self.black_mode = False     # v2.3.4: 출력 비활성화와 블랙 송출 구분
        self.last_frame_at = 0.0    # 실제 프레임을 ffmpeg에 쓴 마지막 시각
        self.auto_retry_paused = False   # v2.3.1: 자동 재연결을 멈췄는지([SDI 재검색]으로 해제)
        self._lat = {"last_ms": 0.0, "wait_avg_ms": 0.0, "write_avg_ms": 0.0,
                     "latency_avg_ms": 0.0, "latency_max_ms": 0.0, "samples": 0}

    # --- 명령 -------------------------------------------------------------
    def build_cmd(self, device):
        std = self.std
        argv = [S.FFMPEG, "-hide_banner", "-loglevel", "error",
                "-filter_threads", "1", "-threads", "1",
                "-f", "rawvideo", "-pix_fmt", "uyvy422",
                "-s", f"{std['w']}x{std['h']}",
                "-r", f"{std['num']}/{std['den']}", "-i", "pipe:0",
                # ffmpeg 8은 소리 입력을 기본 5초(probesize)만큼 모아야 열린다.
                # 소리는 실시간으로 오므로 그만큼 기다리면 출력이 5초 늦게 시작한다
                # (ffmpeg 9는 바로 열린다). 포맷을 이미 아므로 32바이트만 본다.
                "-probesize", "32", "-analyzeduration", "0",
                "-f", "s16le", "-ar", str(S.AUDIO_RATE), "-ac", "2",
                "-i", f"tcp://127.0.0.1:{self.audio_port}"]
        vf = ["-vf", f"setfield={std['setfield']}"] if std.get("setfield") else []
        maps = ["-map", "0:v:0", "-map", "1:a:0"]
        if not device or device == "__test__":
            # 하드웨어 없이 전체 경로를 확인하는 널 출력
            return argv + maps + vf + ["-f", "null", "-"]
        if device.startswith("file:"):
            # 프로그램 화면을 파일로 남긴다 (시험·확인용)
            return argv + maps + vf + [
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-g", "30", "-c:a", "aac", "-b:a", "128k",
                # 조각 MP4: 정지가 늦어도 파일이 그대로 재생된다 (시험·확인용)
                "-movflags", "frag_keyframe+empty_moov+default_base_moof",
                "-f", "mp4", "-y", device[5:]]
        return argv + maps + vf + [
            "-c:v", "rawvideo", "-pix_fmt", "uyvy422",
            "-c:a", "pcm_s16le", *S.decklink_output_tail(device)]

    def start(self, device=None, std=None):
        with self._io_lock:
            self._starting = True
            try:
                return self._start(device, std)
            except Exception as e:
                # v2.4.1: 시작 중 예외가 나도 잡아 둔 자원 잠금을 반드시 풀어 데드락을 막는다
                try:
                    self.stop()
                except Exception:
                    pass
                self.error = f"{self.label} SDI 출력 시작 오류: {e}"
                return False, self.error
            finally:
                self._starting = False

    # --- v2.4.1 자원 잠금·소유권 --------------------------------------------
    def _acquire_locks(self, device):
        """실장비 자원 잠금 + PGM/PVW 채널 소유권을 함께 얻는다(fail-closed)."""
        self.last_lock_conflict = None
        lm = S._hardware_locks()
        if lm is not None:
            resource = S._decklink_lock_resource(self.role, device, self.direction)
            res = lm.acquire(
                resource, self.owner, priority=self.priority,
                ttl=self.lock_ttl, engine=self.engine_id,
                meta={"role": self.role, "device": str(device or ""),
                      "label": self.label})
            if not res.get("ok"):
                conflict = S._lock_conflict_dict(res)
                self.last_lock_conflict = conflict
                self._lock_resource = ""
                self._lock_lease = None
                return conflict
            self._lock_resource = resource
            self._lock_lease = res.get("lease_id")
        conflict, newly = S._acquire_ownership_channels(self.role, self.owner)
        if conflict is not None:
            # 채널 소유권을 못 얻으면 방금 얻은 실장비 잠금을 토큰으로 돌려준다
            self._release_locks(reason="ownership_conflict")
            self.last_lock_conflict = conflict
            return conflict
        self._owned_channels = list(newly)
        return None

    def _release_locks(self, lease_id=None, reason="stopped"):
        """잡아 둔 잠금을 토큰 확인을 거쳐 해제한다(이미 풀렸으면 무해)."""
        if lease_id is not None and lease_id != self._lock_lease:
            return          # 이미 새 잠금으로 교체됨 — 남의 잠금은 건드리지 않는다
        token = self._lock_lease
        resource = self._lock_resource
        if resource and token:
            lm = S._hardware_locks()
            if lm is not None:
                try:
                    lm.release(resource, owner=self.owner, lease_id=token,
                               reason=reason)
                except Exception:
                    pass
        self._lock_resource = ""
        self._lock_lease = None
        channels = list(self._owned_channels)
        self._owned_channels = []
        S._release_ownership_channels(channels, self.owner, reason=reason)

    def _clear_queues(self):
        # v2.3.6: 재시작 때 옛 영상·소리 조각이 큐에 남으면 개수가 서로
        # 달라(영상 최대 4, 소리 최대 12) 새 ffmpeg가 그만큼 어긋난 쌍부터
        # 받아 송출 립싱크가 영구히 밀린다. 미리보기는 별도 피드라 맞고
        # 덱링크 송출만 어긋나던 원인. 시작 전에 둘 다 비운다.
        for q in (self._frame_q, self._audio_q):
            while True:
                try:
                    q.get_nowait()
                except Exception:
                    break

    def _start(self, device=None, std=None):
        self.stop()
        self._clear_queues()
        self.auto_retry_paused = False
        if device is None:
            device = S.load_settings().get(self.port_key, "")
        self.device = device or "__test__"
        if std is not None:
            self.std = std
        else:
            self.std = S.program_standard()
        # v2.4.1: ffmpeg를 열기 전에 실장비 배타 잠금 — 다른 소유자가 쓰는 중이면 fail-closed
        conflict = self._acquire_locks(self.device)
        if conflict is not None:
            self.error = conflict.get("message") or f"{self.label} 자원이 사용 중입니다."
            return False, self.error
        try:
            self._audio_srv, self.audio_port = S._listen_local()
        except OSError as e:
            self._release_locks(reason="start_error")
            self.error = f"{self.label} 소리 포트를 열 수 없습니다: {e}"
            return False, self.error
        cmd = self.build_cmd(self.device)
        try:
            proc = S._popen_hidden(cmd, stdin=S.subprocess.PIPE,
                                    stdout=S.subprocess.DEVNULL,
                                    stderr=S.subprocess.PIPE)
        except Exception as e:
            self._close_socket()
            self._release_locks(reason="start_error")
            self.error = f"ffmpeg 실행 실패: {e}"
            return False, self.error
        with self.lock:
            self.proc = proc
            self.error = ""
            self.written = 0
            self.last_frame_at = 0.0
            self.black_mode = False
            self._pair_state = {}   # 재시작하면 이전 짝맞춤 빚을 버린다
            self.audio_sent = 0
            self.dropped = 0
            self.started_at = S.time.time()
            self._lat = {"last_ms": 0.0, "wait_avg_ms": 0.0, "write_avg_ms": 0.0,
                         "latency_avg_ms": 0.0, "latency_max_ms": 0.0, "samples": 0}
            self._run = True
        S.log_event("program", f"{self.label} 출력 시작: device={self.device} "
                             f"std={self.std.get('label')}")
        S.threading.Thread(target=self._watch,
                         args=(proc, self._lock_lease), daemon=True).start()
        S.threading.Thread(target=self._accept_audio, daemon=True).start()
        S.threading.Thread(target=self._audio_writer, daemon=True).start()
        self.feed_thread = S.threading.Thread(target=self._feed, daemon=True,
                                            name=f"out-feed-{self.label}")
        self.feed_thread.start()
        self.writer_thread = S.threading.Thread(target=self._writer, daemon=True,
                                              name=f"out-write-{self.label}")
        self.writer_thread.start()
        # lock 없이 바로 죽었는지 확인한다 (decklink 장치가 없으면 여기서 걸린다)
        end = S.time.time() + 0.8
        while S.time.time() < end and proc.poll() is None:
            S.time.sleep(0.05)
        if proc.poll() is not None:
            reason = (self.error or "").strip().splitlines()
            self.stop()
            self.error = (f"{self.label} SDI 출력 시작 실패: "
                          + (reason[-1] if reason else "장치를 확인하세요."))
            return False, self.error
        S.PROGRAM.start_clock()
        return True, f"{self.label} SDI 출력을 켰습니다 ({self.device})."

    def _watch(self, proc, lease_id=None):
        tail = []
        try:
            for line in proc.stderr:
                line = line.decode("utf-8", "replace").rstrip()
                if not line:
                    continue
                tail.append(line)
                tail = tail[-10:]
                with self.lock:
                    self.error = "\n".join(tail)
        except Exception:
            pass
        finally:
            # v2.4.1: 출력 프로세스가 스스로 끝났으면 그 프로세스가 잡았던 잠금만 푼다
            if lease_id is not None and lease_id == self._lock_lease:
                self._release_locks(lease_id=lease_id, reason="process_exited")
        if tail:
            S.log_event("program", "\n".join(tail[-3:]))

    def _accept_audio(self):
        try:
            conn, _ = self._audio_srv.accept()
            # 소리 보내기가 막혀도 영상까지 멈추지 않게 타임아웃을 둔다
            conn.settimeout(2.0)
            self._audio_conn = conn
            self._audio_conns.append(conn)
            while self._run:
                try:
                    if not conn.recv(65536):      # ffmpeg가 닫으면 끝
                        break
                except S.socket.timeout:
                    continue
        except Exception:
            pass

    def _audio_writer(self):
        """소리를 영상과 따로 보낸다 (영상 1프레임 = 소리 1조각).

        ffmpeg는 입력 두 개를 번갈아 읽는다. 영상 write가 파이프가 차서 막힌
        상태에서 소리까지 같은 스레드로 보내면 서로 기다리다 멈춘다(교착).
        그래서 소리는 이 스레드가 보낸다.

        보낼 소리가 없을 때 무음(1601샘플 = 6,404바이트)을 지어 넣지 않는다.
        정상은 초당 192,000바이트(48kHz·스테레오)인데 무음을 끼우면 128,000
        바이트로 흘러 소리가 끊기고 영상과 어긋난다. 새 프레임이 없으면
        영상도 없으므로 그냥 기다린다.
        """
        while True:
            with self.lock:
                if not self._run:
                    return
                conn = self._audio_conn
            try:
                chunk = self._audio_q.get(timeout=0.2)
            except S.queue.Empty:
                continue                 # 새 프레임이 아직 없다 (영상도 멈춰 있음)
            if conn is None:
                # ffmpeg가 아직 소리 포트에 연결하지 않았다(느린 시작).
                # 이때 조각을 버리면 ffmpeg는 소리를 못 받아 영상 읽기를 멈춘 채로
                # 서 있게 된다. 연결될 때까지(또는 출력을 멈출 때까지) 이 조각을 들고 기다린다.
                while self._run:
                    with self.lock:
                        conn = self._audio_conn
                    if conn is not None:
                        break
                    S.time.sleep(0.02)
                if conn is None:
                    return
            try:
                conn.sendall(chunk)
            except S.socket.timeout:
                # ffmpeg가 소리를 받지 않고 있다. 기다리면 영상까지 멈추므로
                # 그 조각만 버리고 넘어간다.
                with self.lock:
                    self.dropped += 1
                continue
            except Exception:
                return
            with self.lock:
                self.audio_sent += len(chunk)

    def _feed(self):
        """ProgramBus의 새 프레임을 받아 소리는 소리 큐에, 영상은 쓰기 큐에 넣는다.

        ⚠︎ 소리를 영상 쓰기와 같은 스레드에서 보내면 교착한다. ffmpeg는 영상
        한 프레임을 처리하려고 그 시각의 소리를 먼저 읽으므로, 소리 스레드가
        영상 write 뒤에서 막히면(파이프가 참) 아무도 풀어 주지 못한다
        (실측: 2프레임에서 영구 정지). 그래서 소리는 이 스레드가 먼저 넣고
        영상은 따로 쓰는 스레드가 보낸다. 영상 쓰기가 막히는 동안에도 소리는
        몇 프레임 앞서 나가 ffmpeg를 풀어 준다.
        """
        last = 0
        while True:
            with self.lock:
                if not self._run:
                    return
            seq, frame, audio = self.bus.wait_next(last, 0.5)
            if seq == last:
                continue
            last = seq
            if self._starting:
                # v2.3.6: 출력 ffmpeg가 뜨는 동안(최대 0.8초) 시계가 이미
                # 돌고 있으면 큐가 차서 쌍이 깨지고 빚 상한을 넘겨 송출
                # 립싱크가 영구히 어긋난다. 시작이 끝난 뒤 첫 쌍부터
                # 영상·소리를 같이 넣는다 (v2.3.2 상시 송출 때와 같은 조건).
                continue
            if self.silent:
                audio = bytes(len(audio))
            # 밀리면 영상·소리를 쌍으로 버린다 (따로 버리면 립싱크가 밀린다)
            if not hasattr(self, "_pair_state"):
                self._pair_state = {}
            # 프레임에 보낸 시각을 붙여 출력 대기 시간을 잰다 (프레임 내용은 그대로)
            stamped = (frame, S.time.monotonic()) if frame is not None else None
            # 어느 한쪽 큐가 가득 차면 이번 쌍은 둘 다 넣지 않는다.
            # 한쪽만 버려지면 영상·소리 개수가 어긋나 립싱크가 영구히 밀린다.
            if self._frame_q.full() or self._audio_q.full():
                with self.lock:
                    self.dropped += 1
                continue
            dropped = S.put_paired(self._frame_q, self._audio_q,
                                 stamped, audio, self._pair_state)
            if dropped:
                with self.lock:
                    self.dropped += dropped

    def _note_latency(self, wait_ms, write_ms):
        """출력 대기(wait)와 쓰기(backpressure) 시간의 평균·최대를 갱신한다."""
        lat = self._lat
        n = lat["samples"] + 1
        lat["samples"] = n
        a = 0.1 if n > 10 else 1.0 / n
        total = wait_ms + write_ms
        lat["last_ms"] = round(total, 2)
        lat["wait_avg_ms"] = round(lat["wait_avg_ms"] + (wait_ms - lat["wait_avg_ms"]) * a, 2)
        lat["write_avg_ms"] = round(lat["write_avg_ms"] + (write_ms - lat["write_avg_ms"]) * a, 2)
        lat["latency_avg_ms"] = round(lat["latency_avg_ms"] + (total - lat["latency_avg_ms"]) * a, 2)
        if total > lat["latency_max_ms"]:
            lat["latency_max_ms"] = round(total, 2)

    def _writer(self):
        """영상 프레임을 ffmpeg stdin으로 보낸다 (여기서 막혀도 소리는 계속 간다)."""
        while True:
            with self.lock:
                if not self._run:
                    return
                proc = self.proc
            try:
                item = self._frame_q.get(timeout=0.3)
            except S.queue.Empty:
                continue
            if item is None:
                continue
            frame, stamp = item if isinstance(item, tuple) else (item, 0.0)
            if proc is None or proc.poll() is not None:
                continue
            try:
                t0 = S.time.monotonic()
                proc.stdin.write(frame)
                t1 = S.time.monotonic()
                with self.lock:
                    self.written += 1
                    self.last_frame_at = S.time.time()
                    if stamp:
                        self._note_latency((t0 - stamp) * 1000.0,
                                           (t1 - t0) * 1000.0)
            except Exception as e:
                with self.lock:
                    if self._run:
                        self.error = f"프레임 전송 실패: {e}"
                return

    @property
    def running(self):
        with self.lock:
            return self.proc is not None and self.proc.poll() is None

    def status(self):
        with self.lock:
            dev = self.device or ""
            # 실제 SDI 장비 출력 / 화면 미리보기용 테스트(널) 출력 / 파일 기록 구분
            mode = ("preview" if dev in ("", "__test__")
                    else ("file" if dev.startswith("file:") else "hardware"))
            running = self.proc is not None and self.proc.poll() is None
            # v2.3.4: running 변수 하나로 실제 출력을 단정하지 않는다.
            # 연결 여부는 캐시된 장치 목록으로만 보고(상태 조회가 ffmpeg를
            # 새로 띄우지 않게), 프레임이 실제로 나갔는지를 따로 드러낸다.
            cached = S._decklink_cached_output_names()
            connected = (dev in cached) if (mode == "hardware" and cached is not None) else None
            frames_flowing = bool(running and self.written > 0
                                  and S.time.time() - self.last_frame_at < 2.0)
            healthy = bool(running and (frames_flowing
                                        or S.time.time() - self.started_at < 2.0)
                           and not self.reconnecting)
            return {"running": running,
                    "device": self.device,
                    "mode": mode,
                    "hardware": mode == "hardware",
                    "preview": mode == "preview",
                    "desired": bool(getattr(self, "was_running", False)),
                    "connected": connected,
                    "output_supported": (mode != "hardware" or connected is not False),
                    "process_running": running,
                    "healthy": healthy,
                    "frames_flowing": frames_flowing,
                    "frames_written": self.written,
                    "last_frame_at": self.last_frame_at,
                    "black_mode": bool(getattr(self, "black_mode", False)),
                    "reconnecting": bool(self.reconnecting),
                    "auto_retry_paused": bool(getattr(self, "auto_retry_paused", False)),
                    "restarts": int(self.restarts),
                    "written": self.written,
                    "dropped": self.dropped,
                    "pair_overflow": int(getattr(self, "_pair_state", {})
                                         .get("pair_overflow", 0)),
                    "latency": dict(self._lat),
                    "lock": {"resource": getattr(self, "_lock_resource", ""),
                             "lease_id": getattr(self, "_lock_lease", None),
                             "owner": getattr(self, "owner", ""),
                             "conflict": getattr(self, "last_lock_conflict", None)},
                    "error": self.error,
                    "elapsed": (S.time.time() - self.started_at)
                    if self.proc is not None else 0}

    def _close_socket(self):
        conns = list(self._audio_conns)
        self._audio_conns = []
        for obj in [self._audio_conn, self._audio_srv, *conns]:
            S._close_conn(obj)
        self._audio_conn = self._audio_srv = None

    def stop(self):
        """출력을 멈춘다. 어떤 경우에도 여기서 멈춰 서면 안 된다.

        ⚠︎ 예전 코드는 프레임을 보내던 스레드가 stdin에 막혀 있을 때
        `proc.stdin.close()`를 불렀다. 파이썬의 버퍼 잠금은 그 스레드가 잡고
        있어서 close가 영원히 기다린다 -> '송출 끄기'·'정지'·앱 종료가
        아무 반응 없이 멈춘다(재현: 30초 넘게 안 돌아옴). 그래서 지금은
        ① 소리 연결을 끊고 ② 보내는 스레드가 막혀 있으면 프로세스를 먼저
        끝내 쓰기를 풀어 준 뒤 ③ 짧은 타임아웃으로 마무리한다.
        """
        with self._io_lock:
            with self.lock:
                self._run = False
                proc, self.proc = self.proc, None
                feeder = self.feed_thread
                writer = self.writer_thread
                self.feed_thread = None
                self.writer_thread = None
            # 소리 연결을 먼저 닫아야 ffmpeg의 오디오 입력이 EOF로 끝난다.
            self._close_socket()
            me = S.threading.current_thread()
            stuck = False
            for t in (feeder, writer):
                if t is not None and t is not me and t.is_alive():
                    t.join(timeout=0.6)
                    if t.is_alive():
                        stuck = True
            if proc is not None and proc.poll() is None:
                if stuck:
                    # 장치가 응답하지 않아 프레임 쓰기가 막혀 있다:
                    # 프로세스를 끝내야 write가 풀리고 close도 막히지 않는다.
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    for t in (feeder, writer):
                        if t is not None and t is not me and t.is_alive():
                            t.join(timeout=0.8)
                    stuck = any(t is not None and t is not me and t.is_alive()
                                for t in (feeder, writer))
                if not stuck:
                    try:
                        proc.stdin.close()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=1.5)
                except S.subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    try:
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
            # v2.4.1: 출력이 완전히 멈춘 뒤에만 잡아 둔 자원 잠금을 토큰으로 해제한다
            self._release_locks(reason="stopped")
            return True, f"{self.label} SDI 출력을 멈췄습니다."


_PREVIEW_ENCODERS = ("h264_nvenc", "h264_qsv", "h264_amf",
                     "h264_videotoolbox", "libx264")


_PREVIEW_ENCODERS_MACOS = ("h264_videotoolbox", "libx264")


def preview_encoder_order(platform=None):
    """미리보기 인코더 시도 순서 (플랫폼별)."""
    return (S._PREVIEW_ENCODERS_MACOS if (platform or S.sys.platform) == "darwin"
            else S._PREVIEW_ENCODERS)


def ffmpeg_encoder_names():
    """ffmpeg가 실제로 가진 인코더 이름 (한 번만 조사해 둔다)."""
    if S._ENCODER_NAMES is None:
        try:
            r = S._run_hidden([S.FFMPEG, "-hide_banner", "-encoders"],
                               capture_output=True, text=True, timeout=20)
            text = (r.stdout or "") + (r.stderr or "")
        except Exception:
            text = ""
        names = set()
        for line in text.splitlines():
            parts = line.split()
            if len(parts) >= 2 and len(parts[0]) == 6:
                names.add(parts[1])
        S._ENCODER_NAMES = names
    return S._ENCODER_NAMES


def preview_encoder_args():
    """실제로 동작하는 GPU H.264 인코더를 우선 선택하고 CPU로 폴백한다.

    ffmpeg -encoders 목록에 이름이 있다는 것만으로 GPU/드라이버가 정상이라는
    뜻은 아니다. 작은 테스트 프레임을 실제 인코딩해 성공한 장치만 선택한다.
    """
    if S._PREVIEW_ENCODER_CHOICE is not None:
        return S._PREVIEW_ENCODER_CHOICE
    names = S.ffmpeg_encoder_names()
    for enc in S.preview_encoder_order():
        if enc not in names:
            continue
        if enc == "libx264":
            S._PREVIEW_ENCODER_CHOICE = (
                enc, ["-c:v", "libx264", "-preset", "ultrafast",
                      "-tune", "zerolatency", "-threads", "2"])
            return S._PREVIEW_ENCODER_CHOICE
        if enc == "h264_nvenc":
            args = ["-c:v", enc, "-preset", "p1"]
        elif enc == "h264_qsv":
            args = ["-c:v", enc, "-preset", "veryfast"]
        elif enc == "h264_amf":
            args = ["-c:v", enc, "-quality", "speed"]
        elif enc == "h264_videotoolbox":
            args = ["-c:v", enc, "-realtime", "1", "-allow_sw", "1"]
        else:
            args = ["-c:v", enc]
        # 장치가 없거나 드라이버 초기화가 실패하면 다음 인코더로 넘어간다.
        try:
            probe = S._run_hidden(
                [S.FFMPEG, "-hide_banner", "-loglevel", "error",
                 "-f", "lavfi", "-i", "color=c=black:s=64x64:r=1",
                 "-frames:v", "1", *args, "-f", "null", "-"],
                capture_output=True, text=True, timeout=8)
            if probe.returncode == 0:
                S._PREVIEW_ENCODER_CHOICE = (enc, args)
                return S._PREVIEW_ENCODER_CHOICE
        except Exception:
            pass
    # GPU 인코더가 없거나 실제 초기화에 실패하면 기존 CPU 경로를 사용한다.
    if "libx264" in names:
        S._PREVIEW_ENCODER_CHOICE = (
            "libx264", ["-c:v", "libx264", "-preset", "ultrafast",
                        "-tune", "zerolatency", "-threads", "2"])
    else:
        S._PREVIEW_ENCODER_CHOICE = ("", [])
    return S._PREVIEW_ENCODER_CHOICE


class ProgramFeed:
    """화면 하나를 960x540 H.264(fMP4)로 인코딩해 브라우저에 보여 준다.

    CPU(x264)로 인코딩해 NVENC 세션(소비자용 8개 한도)을 쓰지 않는다.
    브라우저가 끊겨도 이 프로세스만 영향을 받고 ProgramOut은 그대로다.
    bus를 지정하면 PGM/PVW 중 그 화면을 미리보기로 보낸다.

    ■ 미리보기가 검게 나오던 원인과 대책 (v2.0.2)
      - 1초짜리 조각(-g 30)이라 ftyp/moov가 1.2초, 첫 화면이 2.2초 뒤에야
        도착했다 → 200ms 조각으로 잘라 첫 화면이 곧바로 뜬다.
      - ffmpeg가 한 번 죽으면(소리 포트 경쟁·인코더 없음 등) 아무도 다시
        켜지 않아 브라우저가 영원히 검은 화면이었다 → 스스로 다시 켠다.
      - ffmpeg에 H.264 인코더가 없으면 MJPEG(multipart JPEG)로 내려간다.
        그림이 아무것도 안 나오는 것보다 낫고, 이때는 <img>로 보여 준다.
    """

    MAX_RESTARTS = 5

    def __init__(self, bus=None, name="PGM"):
        self.proc = None
        self.name = name
        self.bus = bus or S.PROGRAM.bus
        self.error = ""
        self.subs = []
        self.lock = S.threading.Lock()
        self.init_seg = b""
        self.init_ready = S.threading.Event(); self._pair_state = {}  # 재시작하면 이전 짝맞춤 빚을 버린다 (남으면 오디오가 굶어 init이 안 된다)         self.audio_sent = 0
        self._run = False
        self._want = False
        self._io_lock = S.threading.RLock()
        self._supervisor = None
        self.restarts = 0
        self.mode = "fmp4"          # fmp4 | mjpeg
        self.encoder = ""
        self._audio_q = S.queue.Queue(maxsize=12)
        self._frame_q = S.queue.Queue(maxsize=4)
        self.writer_thread = None
        self._audio_srv = None
        self._audio_conn = None
        self._audio_conns = []
        self.audio_port = 0
        self.audio_sent = 0
        self.dropped = 0
        self.frames = 0
        self.feed_thread = None
        self.std = S.program_standard()
        self.started_at = 0.0

    # --- 시작/정지 --------------------------------------------------------
    def start(self):
        """미리보기 ffmpeg를 켠다 (이미 살아 있으면 그대로)."""
        with self._io_lock:
            if self._want and self.proc is not None and self.proc.poll() is None:
                return True, ""
            self.stop()
            ok, err = self._spawn()
            if not ok:
                return False, err
            with self.lock:
                self._want = True
            self._ensure_supervisor()
            return True, ""

    def _spawn(self):
        std = S.program_standard()
        self.std = std
        with self.lock:
            self.error = ""
            self.init_seg = b""
            self.frames = 0
            self.restarts = self.restarts       # 그대로 (감시 스레드가 센다)
        self.init_ready.clear(); self._pair_state = {}; self.audio_sent = 0  # 재시작하면 이전 짝맞춤 빚을 버린다
        enc, enc_args = S.preview_encoder_args()
        self.encoder = enc
        self.mode = "fmp4" if enc else "mjpeg"
        return self._spawn_ffmpeg(std, enc_args)

    def _spawn_ffmpeg(self, std, enc_args):
        need_audio = self.mode == "fmp4"
        if need_audio:
            try:
                self._audio_srv, self.audio_port = S._listen_local()
            except OSError as e:
                self.error = f"미리보기 소리 포트를 열 수 없습니다: {e}"
                return False, self.error
        w = min(S.PROGRAM_PREVIEW_W, std["w"])
        h = int(round(std["h"] * w / std["w"] / 2)) * 2
        # SDI로는 필드를 그대로 보내더라도 브라우저 미리보기는 프로그레시브
        # 화면이므로 디인터레이스해서 보여 준다.
        vf = []
        if std.get("setfield") == "tff":
            vf.append("yadif=0:-1:0")
        vf.extend([f"scale={w}:{h}", "setsar=1", "format=yuv420p"])
        cmd = [S.FFMPEG, "-hide_banner", "-loglevel", "error",
               "-filter_threads", "1",
               "-f", "rawvideo", "-pix_fmt", "uyvy422",
               "-s", f"{std['w']}x{std['h']}",
               "-r", f"{std['num']}/{std['den']}", "-i", "pipe:0"]
        if need_audio:
            # ffmpeg 8은 소리 입력을 기본 5초만큼 모아야 열려 미리보기가 늦는다
            cmd += ["-probesize", "32", "-analyzeduration", "0",
                    "-f", "s16le", "-ar", str(S.AUDIO_RATE), "-ac", "2",
                    "-i", f"tcp://127.0.0.1:{self.audio_port}"]
        cmd += ["-vf", ",".join(vf), *enc_args]
        if need_audio:
            cmd += ["-map", "0:v:0", "-map", "1:a:0",
                    "-b:v", "2500k", "-g", "15", "-sc_threshold", "0",
                    "-c:a", "aac", "-b:a", "128k", "-ar", str(S.AUDIO_RATE),
                    "-ac", "2",
                    "-f", "mp4",
                    # 200ms 조각: 첫 화면이 0.2~0.4초 만에 뜬다(1초 조각이면 2.2초).
                    "-movflags", "frag_keyframe+empty_moov+default_base_moof",
                    "-frag_duration", "200000", "-flush_packets", "1",
                    "pipe:1"]
        else:
            # H.264 인코더가 없는 ffmpeg: 그림만이라도 확실히 보이게 MJPEG
            cmd += ["-map", "0:v:0", "-an", "-q:v", "6", "-r", "10",
                    "-f", "mjpeg", "pipe:1"]
        try:
            proc = S._popen_hidden(cmd, stdin=S.subprocess.PIPE,
                                    stdout=S.subprocess.PIPE,
                                    stderr=S.subprocess.PIPE)
        except Exception as e:
            self._close_socket()
            self.error = f"미리보기 ffmpeg 실행 실패: {e}"
            return False, self.error
        with self.lock:
            self.proc = proc
            self._run = True
            self.started_at = S.time.time()
        self.init_ready.clear(); self._pair_state = {}; self.audio_sent = 0  # 재시작하면 이전 짝맞춤 빚을 버린다
        S.threading.Thread(target=self._respond, daemon=True,
                         name=f"feed-read-{self.name}").start()
        if need_audio:
            S.threading.Thread(target=self._accept_audio, daemon=True).start()
            S.threading.Thread(target=self._audio_writer, daemon=True).start()
        self.feed_thread = S.threading.Thread(target=self._feed, daemon=True,
                                            name=f"feed-{self.name}")
        self.feed_thread.start()
        self.writer_thread = S.threading.Thread(target=self._writer, daemon=True,
                                              name=f"feed-write-{self.name}")
        self.writer_thread.start()
        S.threading.Thread(target=self._watch, args=(proc,), daemon=True).start()
        S.log_event("program", f"{self.name} 미리보기 시작: {self.mode}"
                             + (f" ({self.encoder})" if self.encoder else ""))
        return True, ""

    # --- 스스로 다시 켜기 --------------------------------------------------
    def _ensure_supervisor(self):
        with self.lock:
            if self._supervisor is not None and self._supervisor.is_alive():
                return
            self._supervisor = S.threading.Thread(
                target=self._supervise, daemon=True,
                name=f"feed-watch-{self.name}")
            self._supervisor.start()

    def _supervise(self):
        """미리보기 ffmpeg가 죽으면 다시 켠다 (검은 화면으로 남지 않게)."""
        while True:
            S.time.sleep(0.4)
            with self.lock:
                if not self._want:
                    return
                proc = self.proc
                started = self.started_at
            if proc is None:
                continue
            if proc.poll() is None:
                # 10초 넘게 잘 돌고 있으면 재시작 횟수를 되돌린다
                if self.restarts and S.time.time() - started > 10:
                    with self.lock:
                        self.restarts = 0
                continue
            with self.lock:
                if not self._want:
                    return
                restarts = self.restarts
            if restarts >= self.MAX_RESTARTS:
                with self.lock:
                    if "다시 켜지 못했습니다" not in self.error:
                        self.error = ((self.error or "미리보기 ffmpeg가 계속 멈춥니다.")
                                      + f" (자동 재시작 {self.MAX_RESTARTS}회 실패)")
                continue
            with self.lock:
                self.restarts += 1
            S.log_event("program", f"{self.name} 미리보기 ffmpeg가 멈춰 다시 켭니다 "
                                 f"({restarts + 1}/{self.MAX_RESTARTS})")
            self._broadcast(None)      # 붙어 있던 브라우저는 끊고 다시 붙는다
            try:
                self.start()
            except Exception as e:
                with self.lock:
                    self.error = f"미리보기 다시 켜기 실패: {e}"

    def _watch(self, proc):
        tail = []
        try:
            for line in proc.stderr:
                line = line.decode("utf-8", "replace").rstrip()
                if not line:
                    continue
                tail.append(line)
                tail = tail[-10:]
                with self.lock:
                    self.error = "\n".join(tail)
        except Exception:
            pass
        if tail:
            S.log_event("program", f"{self.name} 미리보기: " + tail[-2])

    # --- 소리(영상과 1:1) --------------------------------------------------
    def _accept_audio(self):
        try:
            conn, _ = self._audio_srv.accept()
            conn.settimeout(2.0)
            self._audio_conn = conn
            self._audio_conns.append(conn)
            while self._run:
                try:
                    if not conn.recv(65536):
                        break
                except S.socket.timeout:
                    continue
        except Exception:
            pass

    def _audio_writer(self):
        """소리를 영상과 1:1로 보낸다 (무음을 지어 넣지 않는다).

        예전에는 큐가 비면 50ms마다 무음(1601샘플)을 끼워 넣어 초당 128KB로
        흘렀다. 정상은 192KB라 그때마다 소리가 끊기고 늦어졌다.
        """
        while True:
            with self.lock:
                if not self._run:
                    return
                conn = self._audio_conn
            try:
                chunk = self._audio_q.get(timeout=0.2)
            except S.queue.Empty:
                continue
            if conn is None:
                # ffmpeg가 아직 소리 포트에 연결하지 않았다(느린 시작).
                # 이때 조각을 버리면 ffmpeg는 소리를 못 받아 영상 읽기를 멈춘 채로
                # 서 있게 된다(미리보기 초기화가 오지 않음). 연결될 때까지 기다린다.
                while self._run:
                    with self.lock:
                        conn = self._audio_conn
                    if conn is not None:
                        break
                    S.time.sleep(0.02)
                if conn is None:
                    return
            try:
                conn.sendall(chunk)
            except S.socket.timeout:
                with self.lock:
                    self.dropped += 1
                continue
            except Exception:
                return
            with self.lock:
                self.audio_sent += len(chunk)

    def _feed(self):
        """버스 프레임을 받아 소리는 소리 큐에, 영상은 쓰기 큐에 넣는다.

        소리를 영상 쓰기와 같은 스레드에서 보내면 ffmpeg가 그 시각의 소리를
        기다리는 동안 서로 막혀 교착한다. 소리는 먼저 넣고 영상은 따로 쓴다.
        """
        last = 0
        step = 0
        while True:
            with self.lock:
                if not self._run:
                    return
                mode = self.mode
            seq, frame, audio = self.bus.wait_next(last, 0.5)
            if seq == last:
                continue
            last = seq
            if mode == "mjpeg":
                # MJPEG는 10fps면 충분하다: 프레임을 절반만 넘겨 CPU를 아끼고,
                # 실제 출력은 ffmpeg가 -r 10으로 맞춘다.
                step = (step + 1) % 2
                if step:
                    continue
            if mode == "mjpeg":
                try:
                    self._frame_q.put_nowait(frame)
                except S.queue.Full:
                    try:
                        self._frame_q.get_nowait()
                        self._frame_q.put_nowait(frame)
                    except Exception:
                        pass
                    with self.lock:
                        self.dropped += 1
            else:
                if not hasattr(self, "_pair_state"):
                    self._pair_state = {}
                dropped = S.put_paired(self._frame_q, self._audio_q,
                                     frame, audio, self._pair_state)
                if dropped:
                    with self.lock:
                        self.dropped += dropped

    def _writer(self):
        """영상 프레임을 미리보기 ffmpeg stdin으로 보낸다."""
        while True:
            with self.lock:
                if not self._run:
                    return
                proc = self.proc
            try:
                frame = self._frame_q.get(timeout=0.3)
            except S.queue.Empty:
                continue
            if frame is None:
                continue
            if proc is None or proc.poll() is not None:
                continue
            try:
                proc.stdin.write(frame)
                with self.lock:
                    self.frames += 1
            except Exception:
                return

    def _respond(self):
        """ffmpeg 출력을 조각 단위로 잘라 구독자에게 나눠 준다."""
        def _init(box):
            with self.lock:
                self.init_seg += box

        def _box(chunk):
            self._broadcast(chunk)

        try:
            if self.mode == "mjpeg":
                self._pump_mjpeg(self.proc.stdout, _box)
            else:
                S.pump_fmp4(self.proc.stdout, _init, _box, self.init_ready.set)
        except Exception:
            pass
        finally:
            self.init_ready.set()
            self._broadcast(None)

    def _pump_mjpeg(self, stdout, on_frame):
        """MJPEG 파이프에서 JPEG 한 장(SOI~EOI)씩 잘라 낸다."""
        buf = bytearray()
        reader = getattr(stdout, "read1", stdout.read)
        started = False
        while True:
            chunk = reader(65536)
            if not chunk:
                return
            buf += chunk
            while True:
                if not started:
                    i = buf.find(b"\xff\xd8")
                    if i < 0:
                        del buf[:max(0, len(buf) - 1)]
                        break
                    del buf[:i]
                    started = True
                j = buf.find(b"\xff\xd9")
                if j < 0:
                    break
                frame = bytes(buf[:j + 2])
                del buf[:j + 2]
                started = False
                on_frame(frame)

    def _broadcast(self, chunk):
        with self.lock:
            subs = list(self.subs)
        for q in subs:
            try:
                q.put_nowait(chunk)
            except S.queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(chunk)
                except Exception:
                    pass

    def subscribe(self):
        q = S.queue.Queue(maxsize=300)
        with self.lock:
            self.subs.append(q)
            init = self.init_seg
        S.PROGRAM.note_preview(1)
        return q, init

    def unsubscribe(self, q):
        with self.lock:
            if q in self.subs:
                self.subs.remove(q)
        S.PROGRAM.note_preview(-1)

    def _close_socket(self):
        conns = list(self._audio_conns)
        self._audio_conns = []
        for obj in [self._audio_conn, self._audio_srv, *conns]:
            S._close_conn(obj)
        self._audio_conn = self._audio_srv = None

    def status(self):
        with self.lock:
            return {"running": self.proc is not None and self.proc.poll() is None,
                    "clients": len(self.subs), "frames": self.frames,
                    "mode": self.mode, "encoder": self.encoder,
                    "restarts": self.restarts,
                    "dropped": self.dropped,
                    "pair_overflow": int(getattr(self, "_pair_state", {})
                                         .get("pair_overflow", 0)),
                    "error": self.error}

    def stop(self):
        with self._io_lock:
            with self.lock:
                self._want = False
                self._run = False
                proc, self.proc = self.proc, None
            self._close_socket()
            me = S.threading.current_thread()
            for t in (self.feed_thread, self.writer_thread):
                if t is not None and t is not me and t.is_alive():
                    t.join(timeout=0.5)
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=2)
                except Exception:
                    pass
            self.feed_thread = self.writer_thread = None
            self._broadcast(None)
            return True, ""


class MonitorOut:
    """2번 SDI 모니터 출력. 프로세스는 하나로 유지하고 프레임 소스만 바꾼다.

    소스: program(프로그램 화면) / ch1 / ch2(녹화 채널 신호).
    소스를 바꿔도 덱링크 프로세스는 그대로라 모니터에 블링크가 없다.
    같은 입력 포트를 두 번 열지 않는다: CH1/CH2는 녹화 파이프라인의 로컬
    피드(FeedBroker)에서 받는다.
    """

    SOURCES = ("program", "ch1", "ch2")

    def __init__(self):
        self.proc = None
        self.device = ""
        self.source = "program"
        self.selected = 1
        self.error = ""
        self.lock = S.threading.Lock()
        self._run = False
        self._thread = None
        self._hold = None
        self._audio_q = S.queue.Queue(maxsize=12)
        self._frame_q = S.queue.Queue(maxsize=4)
        self.writer_thread = None
        self._audio_srv = None
        self._audio_conn = None
        self._audio_conns = []
        self.audio_port = 0
        self._ch_dec = {1: None, 2: None}
        self.frames = 0
        self.dropped = 0
        # v2.4.1: 모니터 출력 포트 실장비 잠금
        self._lock_resource = ""
        self._lock_lease = None
        self.last_lock_conflict = None

    def _acquire_hw_lock(self, device):
        self.last_lock_conflict = None
        lm = S._hardware_locks()
        if lm is None:
            return None
        resource = S._decklink_lock_resource("monitor_out", device, "out")
        res = lm.acquire(resource, "monitor", priority=S.PRIORITY_MONITORING,
                         ttl=None, engine="monitor",
                         meta={"role": "monitor_out", "device": str(device or "")})
        if not res.get("ok"):
            conflict = S._lock_conflict_dict(res)
            self.last_lock_conflict = conflict
            return conflict
        self._lock_resource = resource
        self._lock_lease = res.get("lease_id")
        return None

    def _release_hw_lock(self, lease_id=None, reason="stopped"):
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
                lm.release(resource, owner="monitor", lease_id=token,
                           reason=reason)
            except Exception:
                pass

    def build_cmd(self, device):
        std = S.program_standard()
        self.std = std
        argv = [S.FFMPEG, "-hide_banner", "-loglevel", "error",
                "-f", "rawvideo", "-pix_fmt", "uyvy422",
                "-s", f"{std['w']}x{std['h']}",
                "-r", f"{std['num']}/{std['den']}", "-i", "pipe:0",
                # ffmpeg 8은 소리 입력을 기본 5초만큼 모아야 열린다 (ProgramOut과 같은 이유)
                "-probesize", "32", "-analyzeduration", "0",
                "-f", "s16le", "-ar", str(S.AUDIO_RATE), "-ac", "2",
                "-i", f"tcp://127.0.0.1:{self.audio_port}"]
        vf = ["-vf", f"setfield={std['setfield']}"] if std.get("setfield") else []
        maps = ["-map", "0:v:0", "-map", "1:a:0"]
        if not device or device == "__test__":
            return argv + maps + vf + ["-f", "null", "-"]
        return argv + maps + vf + [
            "-c:v", "rawvideo", "-pix_fmt", "uyvy422",
            "-c:a", "pcm_s16le", *S.decklink_output_tail(device)]

    def start(self, channel=None, device=None):
        """channel: 1/2(녹화 채널) 또는 "program"/None(프로그램)."""
        if channel is not None:
            src = f"ch{channel}" if channel in (1, 2) else "program"
            if src.startswith("ch"):
                with self.lock:
                    self.selected = channel
                ok, msg = self._check_channel(channel)
                if not ok:
                    self.stop()
                    self.error = msg
                    return False, msg
            self.source = src
        if device is None:
            device = S.load_settings().get("port_monitor_out", "")
        with self.lock:
            same = (self.proc is not None and self.proc.poll() is None
                    and self.device == (device or "__test__"))
        if same:
            return True, f"모니터 출력 중입니다 ({self.source})."
        self.stop()
        self.device = device or "__test__"
        # v2.4.1: 모니터 출력도 실장비 잠금을 먼저 얻는다 (PGM 잠금은 건드리지 않는다)
        conflict = self._acquire_hw_lock(self.device)
        if conflict is not None:
            self.error = conflict.get("message") or "모니터 출력 자원이 사용 중입니다."
            return False, self.error
        try:
            self._audio_srv, self.audio_port = S._listen_local()
        except OSError as e:
            self._release_hw_lock(reason="start_error")
            self.error = f"모니터 소리 포트를 열 수 없습니다: {e}"
            return False, self.error
        cmd = self.build_cmd(self.device)
        try:
            proc = S._popen_hidden(cmd, stdin=S.subprocess.PIPE,
                                    stdout=S.subprocess.DEVNULL,
                                    stderr=S.subprocess.PIPE)
        except Exception as e:
            self._close_socket()
            self._release_hw_lock(reason="start_error")
            self.error = f"ffmpeg 실행 실패: {e}"
            return False, self.error
        with self.lock:
            self.proc = proc
            self.error = ""
            self._run = True
        S.threading.Thread(target=self._watch, args=(proc,), daemon=True).start()
        S.threading.Thread(target=self._accept_audio, daemon=True).start()
        S.threading.Thread(target=self._audio_writer, daemon=True).start()
        self._thread = S.threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        self.writer_thread = S.threading.Thread(target=self._writer, daemon=True)
        self.writer_thread.start()
        end = S.time.time() + 0.7
        while S.time.time() < end and proc.poll() is None:
            S.time.sleep(0.05)
        if proc.poll() is not None:
            reason = (self.error or "").strip().splitlines()
            self.stop()
            self.error = ("모니터 출력 시작 실패: "
                          + (reason[-1] if reason else "장치를 확인하세요."))
            return False, self.error
        return True, f"모니터 출력: {self.source} → {self.device}"

    def _check_channel(self, channel):
        rec = S.RECORDERS.get(channel)
        if rec is None or not rec.status()["recording"]:
            return False, f"채널 {channel}이 녹화 중이 아닙니다."
        if not rec.monitor_feed:
            return False, ("녹화 시작 때 모니터 피드가 없었습니다. "
                           "녹화를 다시 시작해 주세요.")
        return True, ""

    def set_source(self, source):
        """소스만 바꾼다 → 덱링크 프로세스는 그대로라 블링크가 없다."""
        if source not in self.SOURCES:
            return False, "모니터 소스는 program/ch1/ch2 중 하나입니다."
        if source.startswith("ch"):
            ch = int(source[2])
            ok, msg = self._check_channel(ch)
            if not ok:
                return False, msg
            with self.lock:
                self.selected = ch
        with self.lock:
            self.source = source
            self._hold = None
            if source != "program":
                self._stop_ch_decoders(keep=int(source[2]))
        return True, f"모니터 소스: {source}"

    def _accept_audio(self):
        try:
            conn, _ = self._audio_srv.accept()
            conn.settimeout(10)
            self._audio_conn = conn
            self._audio_conns.append(conn)
            while self._run:
                if not conn.recv(65536):
                    break
        except Exception:
            pass

    def _channel_decoder(self, ch):
        dec = self._ch_dec.get(ch)
        if dec is not None and dec.alive and not dec.eof:
            return dec
        if dec is not None:
            dec.stop()
        std = S.program_standard()
        args = ["-fflags", "nobuffer", "-flags", "low_delay",
                "-probesize", "1000000", "-analyzeduration", "1000000",
                "-i", f"tcp://127.0.0.1:{S.MONITOR_OUT_BASE + ch}"]
        dec = S.RawDecoder(f"mon{ch}", args, std, has_audio=True, buffer_max=6)
        ok, _err = dec.start()
        if not ok:
            return None
        self._ch_dec[ch] = dec
        return dec

    def _stop_ch_decoders(self, keep=None):
        for ch, dec in list(self._ch_dec.items()):
            if keep is not None and ch == keep:
                continue
            if dec is not None:
                dec.stop()
            self._ch_dec[ch] = None

    def _audio_writer(self):
        """소리를 영상과 따로 보낸다 (영상 1프레임 = 소리 1조각).

        무음을 지어 넣지 않는다. 50ms마다 무음(1601샘플=6,404바이트)을 끼우면
        초당 128KB로 흘러 정상(192KB)보다 느려져 소리가 끊기고 늦어진다.
        """
        while True:
            with self.lock:
                if not self._run:
                    return
                conn = self._audio_conn
            try:
                chunk = self._audio_q.get(timeout=0.2)
            except S.queue.Empty:
                continue
            if conn is None:
                # ffmpeg가 아직 소리 포트에 연결하지 않았다(느린 시작).
                # 조각을 버리면 ffmpeg가 소리를 못 받아 영상 읽기를 멈춘다.
                while self._run:
                    with self.lock:
                        conn = self._audio_conn
                    if conn is not None:
                        break
                    S.time.sleep(0.02)
                if conn is None:
                    return
            try:
                conn.sendall(chunk)
            except Exception:
                return

    def _write_frame(self, proc, frame, audio):
        """모니터 ffmpeg로 한 프레임을 보낸다. 성공 여부를 돌려준다.

        소리는 먼저 큐에 넣고, 영상은 따로 쓰는 스레드가 보낸다(교착 방지).
        """
        try:
            if not hasattr(self, "_pair_state"):
                self._pair_state = {}
            S.put_paired(self._frame_q, self._audio_q,
                       frame, audio, self._pair_state)
            with self.lock:
                self.frames += 1
            return True
        except S.queue.Full:
            with self.lock:
                self.dropped += 1
            return True
        except Exception as e:
            with self.lock:
                if self._run:
                    self.error = f"모니터 프레임 전송 실패: {e}"
            return False

    def _writer(self):
        """영상 프레임을 모니터 ffmpeg stdin으로 보낸다."""
        while True:
            with self.lock:
                if not self._run:
                    return
                proc = self.proc
            try:
                frame = self._frame_q.get(timeout=0.3)
            except S.queue.Empty:
                continue
            if frame is None:
                continue
            if proc is None or proc.poll() is not None:
                continue
            try:
                proc.stdin.write(frame)
            except Exception as e:
                with self.lock:
                    if self._run:
                        self.error = f"모니터 프레임 전송 실패: {e}"
                return

    def _loop(self):
        std = S.program_standard()
        prev_source = None
        ch_start = S.time.monotonic()
        ch_n = 0
        last_prog_seq = 0
        while True:
            with self.lock:
                if not self._run:
                    return
                proc = self.proc
                source = self.source
            if proc is None or proc.poll() is not None:
                return
            if source != prev_source:
                prev_source = source
                ch_start = S.time.monotonic()
                ch_n = 0
            if source == "program":
                # 1번 출력(ProgramOut._feed)과 같은 ProgramBus 순번을 따라간다.
                # 자체 시계로 peek()하면 같은 프레임을 두 번 보내거나 건너뛰어
                # 2번 SDI에 중복·누락이 생긴다.
                seq, frame, audio = S.PROGRAM.bus.wait_next(last_prog_seq, 0.2)
                if seq == last_prog_seq:
                    continue
                last_prog_seq = seq
                with self.lock:
                    if not self._run:
                        return
                    if self.source != "program":
                        continue
                body = audio if audio else S.silence(1601)
                if frame:
                    with self.lock:
                        self._hold = frame
                else:
                    frame = self._hold or S.PROGRAM_BLACK.setdefault(
                        id(std), S._black_frame(std))
                if not self._write_frame(proc, frame, body):
                    return
                continue
            ch_n += 1
            samples = S.program_samples(std, ch_n)
            frame, audio = self._next_pack(source, samples, std)
            if not self._write_frame(proc, frame, audio):
                return
            target = ch_start + ch_n * std["den"] / std["num"]
            delay = target - S.time.monotonic()
            if delay > 0:
                S.time.sleep(min(delay, 0.1))
            else:
                with self.lock:
                    self.dropped += 1

    def _next_pack(self, source, samples, std, prog_pack=None):
        if source == "program":
            seq, frame, audio = prog_pack if prog_pack is not None \
                else S.PROGRAM.bus.peek()
            if frame:
                with self.lock:
                    self._hold = frame
                body = audio if audio else S.silence(samples)
            else:
                body = S.silence(samples)
            return (self._hold or S.PROGRAM_BLACK.setdefault(
                id(std), S._black_frame(std))), body
        ch = int(source[2])
        dec = self._channel_decoder(ch)
        frame = dec.take_frame(0) if dec is not None else None
        if frame is not None:
            with self.lock:
                self._hold = frame
            return frame, dec.take_audio(samples)
        return (self._hold or S.PROGRAM_BLACK.setdefault(
            id(std), S._black_frame(std))), S.silence(samples)

    def _watch(self, proc):
        tail = []
        try:
            for line in proc.stderr:
                line = line.decode("utf-8", "replace").rstrip()
                if not line:
                    continue
                tail.append(line)
                tail = tail[-10:]
                with self.lock:
                    self.error = "\n".join(tail)
        except Exception:
            pass

    def status(self):
        with self.lock:
            running = self.proc is not None and self.proc.poll() is None
            return {"running": running,
                    "channel": self.selected if running and
                    self.source.startswith("ch") else 0,
                    "source": self.source if running else "",
                    "selected": self.selected,
                    "device": self.device if running else "",
                    "frames": self.frames,
                    "error": self.error,
                    "lock": {"resource": getattr(self, "_lock_resource", ""),
                             "lease_id": getattr(self, "_lock_lease", None),
                             "owner": "monitor",
                             "conflict": getattr(self, "last_lock_conflict", None)}}

    def _close_socket(self):
        conns = list(self._audio_conns)
        self._audio_conns = []
        for obj in [self._audio_conn, self._audio_srv, *conns]:
            S._close_conn(obj)
        self._audio_conn = self._audio_srv = None

    def stop(self):
        with self.lock:
            self._run = False
            proc, self.proc = self.proc, None
            feeder = self._thread
            writer = self.writer_thread
            self.writer_thread = None
        me = S.threading.current_thread()
        for t in (feeder, writer):
            if t is not None and t is not me and t.is_alive():
                t.join(timeout=0.8)
        self._close_socket()      # 소리 입력을 먼저 끝내야 ffmpeg가 정상 종료한다
        if proc is not None and proc.poll() is None:
            try:
                proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=3)
            except S.subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._stop_ch_decoders()
        self._release_hw_lock(reason="stopped")
        return True, "모니터 출력을 멈췄습니다."

    # 예전 코드 호환 (녹화 탭의 모니터 자동 시작·전환)
    def on_record_start(self, channel, device):
        if self.status()["running"]:
            return True, f"모니터 출력은 {self.source} 유지 중입니다."
        if not device:
            # 2번 포트는 이제 하이퍼덱 1 입력이다. 모니터 출력 포트를 따로
            # 배정하지 않았으면 아무것도 켜지 않는다 (입력 포트를 빼앗지 않게).
            return True, ""
        return self.start(channel, device)

    def on_record_stop(self, channel, device):
        st = self.status()
        if not st["running"]:
            return True, ""
        if st["source"] == f"ch{channel}":
            for ch in (1, 2):
                if ch != channel and S.RECORDERS[ch].status()["recording"]:
                    return self.set_source(f"ch{ch}")
            return self.set_source("program")
        return True, "모니터 출력 유지 중입니다."


class PassthroughOut:
    """3번 패스스루 출력: 2번 하이퍼덱 입력을 재생 엔진을 거치지 않고 내보낸다."""

    def __init__(self):
        self.proc = None
        self.device = ""
        self.input_device = ""
        self.error = ""
        self.was_running = False
        self.reconnecting = False
        self.auto_retry_paused = False
        self.restarts = 0
        self.started_at = 0.0
        self.label = "패스스루"
        self.lock = S.threading.Lock()
        # v2.4.1: 입력·출력 실장비 잠금 (자원 → lease_id)
        self._lock_leases = {}
        self.last_lock_conflict = None

    def _acquire_hw_locks(self, input_device, output_device):
        self.last_lock_conflict = None
        lm = S._hardware_locks()
        if lm is None:
            return None
        resources = [
            S._decklink_lock_resource("passthrough_out", output_device, "out"),
            S._decklink_lock_resource("rec_in", input_device, "in"),
        ]
        res = lm.acquire_many(resources, "passthrough",
                              priority=S.PRIORITY_MONITORING, ttl=None,
                              engine="passthrough",
                              meta={"role": "passthrough_out",
                                    "input_device": str(input_device or ""),
                                    "device": str(output_device or "")})
        if not res.get("ok"):
            conflict = S._lock_conflict_dict(res)
            self.last_lock_conflict = conflict
            return conflict
        self._lock_leases = {r: info.get("lease_id")
                             for r, info in (res.get("leases") or {}).items()}
        return None

    def _release_hw_locks(self, reason="stopped", leases=None):
        current = dict(self._lock_leases)
        if leases is None:
            targets = current
            self._lock_leases = {}
        else:
            targets = {}
            for resource, lease_id in leases.items():
                if current.get(resource) == lease_id:
                    targets[resource] = lease_id
                    current.pop(resource, None)
            self._lock_leases = current
        if not targets:
            return
        lm = S._hardware_locks()
        if lm is None:
            return
        for resource, lease_id in targets.items():
            if not resource or not lease_id:
                continue
            try:
                lm.release(resource, owner="passthrough", lease_id=lease_id,
                           reason=reason)
            except Exception:
                pass

    @property
    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def build_cmd(self, input_device, output_device):
        if input_device == "__test__" or output_device == "__test__":
            return [S.FFMPEG, "-hide_banner", "-loglevel", "error", "-re",
                    "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30000/1001",
                    "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000",
                    "-map", "0:v:0", "-map", "1:a:0", "-f", "null", "-"]
        return [S.FFMPEG, "-hide_banner", "-loglevel", "error",
                "-fflags", "nobuffer", "-flags", "low_delay",
                *S.decklink_input_args(input_device),
                "-map", "0:v:0", "-map", "0:a:0?",
                "-c:v", "rawvideo", "-pix_fmt", "uyvy422",
                "-c:a", "pcm_s16le", *S.decklink_output_tail(output_device)]

    def start(self, input_device, output_device):
        if not input_device or not output_device:
            self.error = "하이퍼덱 입력 또는 패스스루 출력 포트가 비어 있습니다."
            return False, self.error
        if self.running and self.input_device == input_device and self.device == output_device:
            return True, "패스스루 출력 중입니다."
        self.stop()
        # v2.4.1: 입력 포트·출력 포트를 한 번에 잠근다 (하나라도 잡히면 안 열림)
        conflict = self._acquire_hw_locks(input_device, output_device)
        if conflict is not None:
            self.error = conflict.get("message") or "패스스루 자원이 사용 중입니다."
            return False, self.error
        try:
            proc = S._popen_hidden(self.build_cmd(input_device, output_device),
                                    stdin=S.subprocess.DEVNULL,
                                    stdout=S.subprocess.DEVNULL,
                                    stderr=S.subprocess.PIPE)
        except Exception as e:
            self._release_hw_locks(reason="start_error")
            self.error = f"패스스루 ffmpeg 실행 실패: {e}"
            return False, self.error
        with self.lock:
            self.proc, self.device, self.input_device, self.error = proc, output_device, input_device, ""
            self.started_at = S.time.time()
        S.threading.Thread(target=self._watch,
                         args=(proc, dict(self._lock_leases)),
                         daemon=True).start()
        end = S.time.time() + 0.7
        while S.time.time() < end and proc.poll() is None:
            S.time.sleep(0.05)
        if proc.poll() is not None:
            reason = (self.error or "").strip().splitlines()
            self.stop()
            self.error = "패스스루 출력 시작 실패: " + (reason[-1] if reason else "장치를 확인하세요.")
            return False, self.error
        return True, "패스스루 출력도 켰습니다(하이퍼덱 입력 그대로)."

    def _watch(self, proc, leases=None):
        tail = []
        try:
            for line in proc.stderr:
                line = line.decode("utf-8", "replace").rstrip()
                if line:
                    tail = (tail + [line])[-10:]
                    with self.lock:
                        self.error = "\n".join(tail)
        except Exception:
            pass
        finally:
            # 프로세스가 스스로 끝나면 그 출력이 잡았던 잠금만 푼다
            if proc.poll() is not None:
                self._release_hw_locks(reason="process_exited", leases=leases)

    def stop(self):
        with self.lock:
            proc, self.proc = self.proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate(); proc.wait(timeout=2)
            except Exception:
                try: proc.kill()
                except Exception: pass
        self._release_hw_locks(reason="stopped")
        return True, "패스스루 출력을 멈췄습니다."

    def status(self):
        running = self.running
        return {"running": running, "device": self.device if running else "",
                "input_device": self.input_device if running else "",
                "desired": bool(self.was_running),
                "process_running": running,
                "healthy": bool(running and not self.reconnecting),
                "reconnecting": bool(self.reconnecting),
                "auto_retry_paused": bool(self.auto_retry_paused),
                "restarts": int(self.restarts),
                "started_at": self.started_at,
                "lock": {"resources": list(self._lock_leases.keys()),
                         "owner": "passthrough",
                         "conflict": self.last_lock_conflict},
                "error": self.error}


WATCHDOG_TICK = 0.3


WATCHDOG_STABLE_SECONDS = 10.0


WATCHDOG_MAX_BACKOFF = 30.0


WATCHDOG_MAX_FAILS = 5      # 연속 실패가 이만큼이면 자동 재시도를 멈춘다


def _is_hardware_output_device(device):
    """실제 SDI 하드웨어 출력인가 (화면 미리보기 __test__·파일 기록은 아니다)."""
    d = str(device or "")
    return bool(d) and d != "__test__" and not d.startswith("file:")


class ProgramOutputs:
    """PGM(1번)·패스스루(3번) 송출과 미리보기를 한 곳에서 관리한다. 4번은 예비."""

    def __init__(self):
        self.lock = S.threading.Lock()
        self._watchdog = None

    def ensure_watchdog(self):
        with self.lock:
            if self._watchdog is not None:
                return
            self._watchdog = S.threading.Thread(target=self._watch_loop,
                                              daemon=True)
            self._watchdog.start()

    def reset_auto_retry(self, outs=None):
        """[SDI 재검색]·송출 켜기 때: 멈췄던 자동 재연결을 다시 시도하게 한다."""
        for out in (tuple(outs) if outs is not None else (S.PROGRAM_OUT, S.PVW_OUT, S.PASSTHROUGH_OUT)):
            try:
                out.auto_retry_paused = False
            except Exception:
                pass

    def _watch_once(self, outs, state, now=None, wall=None):
        """감시 한 바퀴(스레드·시험 공용). 끊긴 하드웨어 SDI 출력만 다시 연결한다.

        v2.3.1:
        - __test__(화면 미리보기)·file: 출력은 SDI 가 아니므로 감시하지 않는다.
          (SDI 카드 없는 PC 에서 null 출력이 끊길 때마다 ffmpeg 를 다시 띄워
           콘솔 창이 깜박이고 'SDI 출력이 끊겼습니다' 알람이 반복되던 원인)
        - 실패할수록 0.5→1→2→4→8→16→30초로 벌리고, 5번 연속 실패하면 자동 재시도를
          멈춘다. 사용자가 [SDI 재검색]·송출 켜기를 누르면 다시 시작한다.
        - 경고는 끊김 에피소드당 한 번만 보낸다(같은 알람 반복 방지).
        """
        now = S.time.monotonic() if now is None else now
        wall = S.time.time() if wall is None else wall
        for out in outs:
            st = state.setdefault(out.label, {"fails": 0, "next": 0.0,
                                              "alerted": False, "paused": False})
            try:
                if getattr(out, "_starting", False):
                    continue
                if (not getattr(out, "was_running", False)
                        or not S._is_hardware_output_device(getattr(out, "device", ""))):
                    # 사용자가 꺼거나 SDI 하드웨어가 아닌 출력(미리보기) → 감시 대상 아님
                    st.update(fails=0, next=0.0, alerted=False, paused=False)
                    out.reconnecting = False
                    continue
                if getattr(out, "auto_retry_paused", False):
                    st["paused"] = True
                    out.reconnecting = False
                    continue
                if st.get("paused"):
                    # 사용자가 [SDI 재검색] 등으로 다시 시도하라고 했다
                    # (알림 여부 alerted 는 그대로 둔다 — 같은 끊김으로 또 알리지 않는다)
                    st.update(fails=0, next=0.0, paused=False)
                if out.running:
                    out.reconnecting = False
                    started = float(getattr(out, "started_at", 0.0) or 0.0)
                    if started and wall - started > S.WATCHDOG_STABLE_SECONDS:
                        # 10초 넘게 안정적이면 에피소드 종료 → 다음 끊김은 다시 알린다
                        st.update(fails=0, next=0.0, alerted=False)
                    continue
                # 출력 프로세스가 끊겼다
                if not out.reconnecting:
                    out.reconnecting = True
                    st["next"] = 0.0
                if now < st["next"]:
                    continue
                if not st["alerted"]:
                    st["alerted"] = True      # 알림은 끊김 에피소드에 한 번만
                    S.PROGRAM._set_alert(
                        f"{out.label} SDI 출력 연결이 끊겼습니다. 장치·케이블을 확인하세요. "
                        "자동으로 다시 연결합니다.")
                if hasattr(out, "input_device"):
                    ok, msg = out.start(out.input_device, out.device)
                else:
                    ok, msg = out.start(out.device)
                if ok:
                    out.restarts += 1
                    out.reconnecting = False
                    st.update(fails=0, next=0.0)
                else:
                    st["fails"] += 1
                    if st["fails"] >= S.WATCHDOG_MAX_FAILS:
                        # 계속 실패하면 조용히 멈춘다(콘솔 창·재시도 폭주 방지)
                        out.auto_retry_paused = True
                        out.reconnecting = False
                        st["paused"] = True
                        st["next"] = 0.0
                        try:
                            S.log_event("program",
                                      f"{out.label} SDI 자동 재연결을 {st['fails']}번 "
                                      "실패해 멈췄습니다. 장치를 확인하고 "
                                      "[장치 다시 찾기]를 눌러 주세요.")
                        except Exception:
                            pass
                    else:
                        st["next"] = now + min(
                            S.WATCHDOG_MAX_BACKOFF,
                            0.5 * (2 ** min(st["fails"] - 1, 6)))
            except Exception:
                pass
        return state

    def _watch_loop(self, outs=None):
        """SDI 출력이 끊기면(장비 연결 해제 등) 스스로 다시 연결한다."""
        outs = tuple(outs) if outs is not None else (S.PROGRAM_OUT, S.PVW_OUT, S.PASSTHROUGH_OUT)
        state = {}
        while True:
            S.time.sleep(S.WATCHDOG_TICK)
            self._watch_once(outs, state)

    def status(self):
        return {"program": S.PROGRAM.status(), "out": S.PROGRAM_OUT.status(),
                "pvw_out": S.PVW_OUT.status(), "passthrough_out": S.PASSTHROUGH_OUT.status(),
                "feed": S.PROGRAM_FEED.status(), "pvw_feed": S.PVW_FEED.status(),
                "monitor": S.MONITOR.status()}
