"""프로그램 재생 버스·디코더 — ProgramBus(프레임 배포) · RawDecoder(ffmpeg 원본 프레임/오디오) · clip_decoder_args (v2.4.2 #20: server.py 에서 분리).

server.py 전역(FFMPEG·log_event·probe·program_standard 등)은 ``S.<이름>`` 으로
호출 시점에 읽는다. server.py 가 이 모듈의 이름을 그대로 re-export 한다.
"""
from ._server_ns import S
class ProgramBus:
    """만들어진 프레임 한 장을 여러 소비자(덱링크·미리보기·모니터)에게 나눈다.

    소비자가 느리면 지난 프레임은 버리고 최신 프레임을 쓰게 해서,
    한 곳이 느려도 다른 곳의 송출이 밀리지 않는다.
    """

    def __init__(self):
        self.cond = S.threading.Condition()
        self.pack = (0, b"", b"")
        self.seq = 0

    def publish(self, frame, audio):
        with self.cond:
            self.seq += 1
            self.pack = (self.seq, frame, audio)
            self.cond.notify_all()

    def wait_next(self, last_seq, timeout=0.5):
        with self.cond:
            if self.seq == last_seq:
                self.cond.wait(timeout)
            return self.pack

    def peek(self):
        with self.cond:
            return self.pack


class RawDecoder:
    """ffmpeg 하나로 영상(uyvy422 원본 프레임)과 소리(48kHz s16le)를 만든다.

    영상은 stdout 파이프에서 프레임 단위(4,147,200바이트)로 읽고 소리는
    로컬 TCP로 받는다 (윈도우에서 파이프 두 개를 물릴 수 없기 때문).
    프레임 버퍼를 2장으로 묶어 두어, 소비가 멈추면 파이프가 차서 디코더도
    같이 멈춘다 (일시정지 때 클립이 혼자 끝까지 흘러가지 않는다).
    """

    def __init__(self, name, input_args, std, has_audio=True, buffer_max=2,
                 info=None, audio_mode=None):
        self.name = name
        self.input_args = list(input_args)
        self.std = std
        self.info = info or {}
        self.audio_mode = audio_mode or S.load_settings().get("audio_tracks", "auto")
        self.has_audio = has_audio
        self.buffer_max = buffer_max
        self.frame_bytes = S.program_frame_bytes(std)
        self.proc = None
        self.eof = False
        self.error = ""
        self.stderr_tail = []
        self.audio_port = 0
        self.frames = S.collections.deque()
        self.audio_buf = bytearray()
        self.cond = S.threading.Condition()
        self.lock = S.threading.Lock()
        self._srv = None
        self._conn = None
        self._audio_conns = []
        self._run = False
        self._threads = []
        self.started_at = 0.0
        # v2.3.12: 립싱크 계측(늦게 도착해 무음으로 때운 양·버려진 양)과
        # 오디오 딜레이(±ms) 보정 상태. 0ms면 모두 0이라 예전과 똑같이 동작한다.
        self._audio_late = 0
        self._audio_dropped_bytes = 0
        self._audio_delay_ms = 0
        self._audio_delay_prime = 0      # 양수 딜레이: 앞에 채워 넣을 무음(남은 바이트)
        self._audio_delay_skip = 0       # 음수 딜레이: 앞에서 버릴 바이트(남은 바이트)
        self._audio_delay_ready = False
        self._sync_audio_delay_locked()

    def video_filter(self):
        std = self.std
        info = self.info or {}
        # v2.3.12: 영상에도 첫 프레임 PTS를 0으로 맞추는 setpts=PTS-STARTPTS를
        # 넣는다(오디오의 asetpts=PTS-STARTPTS와 짝). 첫 프레임 시작 시각이 0이
        # 아닌 클립에서 남던 초기 A/V 오프셋을 없앤다. 필드 변환(yadif·setfield·
        # fieldorder)보다 앞에 둬 필드 순서·줄바꿈에는 영향을 주지 않는다.
        parts = ["setpts=PTS-STARTPTS"]
        if self.deinterlace:
            parts.append("yadif=0:-1:0")
        elif S.is_interlaced_passthrough(std, info):
            # 1080i 소스 → 1080i 출력: 필드를 그대로 통과시킨다.
            # BFF 소스는 setfield로 표시한 뒤 fieldorder로 실제 필드 줄을
            # 맞바꿔 TFF로 만든다(setfield만으로는 줄이 바뀌지 않는다).
            if info.get("field_order") in S.BFF_FIELD_ORDERS:
                parts.extend(["setfield=bff", "fieldorder=tff"])
            sw = int(info.get("width") or 0)
            sh = int(info.get("height") or 0)
            if sw > 0 and sh > 0 and (sw != std["w"] or sh != std["h"]):
                # 크기를 바꿀 때 interl=1이어야 두 필드를 섞지 않는다.
                parts.append(f"scale={std['w']}:{std['h']}:flags=bicubic:interl=1:"
                             "force_original_aspect_ratio=decrease")
                parts.append(f"pad={std['w']}:{std['h']}:(ow-iw)/2:(oh-ih)/2")
            parts.append("setsar=1")
            parts.append("format=uyvy422")
            return ",".join(parts)
        parts.append(f"fps={std['num']}/{std['den']}")
        parts.append(f"scale={std['w']}:{std['h']}:"
                     "force_original_aspect_ratio=decrease")
        parts.append(f"pad={std['w']}:{std['h']}:(ow-iw)/2:(oh-ih)/2")
        parts.append("setsar=1")
        parts.append("format=uyvy422")
        return ",".join(parts)

    deinterlace = False

    def build_cmd(self):
        """영상은 rawvideo 파이프, 소리는 로컬 TCP로 내보내는 ffmpeg 명령.

        MXF의 모노 트랙 1·2를 L/R로 합치는 경우(amerge)에는 -vf를 쓸 수 없어
        영상·소리를 함께 filter_complex로 만든다.
        """
        argv = [S.FFMPEG, "-hide_banner", "-loglevel", "error",
                "-filter_threads", "1", "-filter_complex_threads", "1",
                *self.input_args]
        if not self.has_audio:
            argv += ["-f", "lavfi", "-i",
                     f"anullsrc=r={S.AUDIO_RATE}:cl=stereo"]
        achain, _has = S.audio_filter_chain(self.info, self.audio_mode)
        if not self.has_audio:
            achain = ""
        vchain = self.video_filter()
        if achain:
            fcomplex = (f"[0:v]{vchain}[v];"
                        f"{achain}aresample={S.AUDIO_RATE}:async=1:first_pts=0,asetpts=PTS-STARTPTS[a]")
            argv += ["-filter_complex", fcomplex,
                     "-map", "[v]", "-f", "rawvideo", "-pix_fmt", "uyvy422",
                     "pipe:1",
                     "-map", "[a]", "-ac", "2", "-f", "s16le",
                     "-ar", str(S.AUDIO_RATE),
                     f"tcp://127.0.0.1:{self.audio_port}"]
        else:
            argv += ["-map", "0:v:0", "-vf", vchain,
                     "-f", "rawvideo", "-pix_fmt", "uyvy422", "pipe:1"]
        return argv

    def start(self):
        self._run = True
        self.eof = False
        self.audio_port = 0
        if self.has_audio:
            try:
                self._srv, port = S._listen_local()
                self.audio_port = port
            except OSError as e:
                return False, f"소리 포트를 열 수 없습니다: {e}"
        cmd = self.build_cmd()
        try:
            self.proc = S._popen_hidden(cmd, stdin=S.subprocess.DEVNULL,
                                        stdout=S.subprocess.PIPE,
                                        stderr=S.subprocess.PIPE)
        except Exception as e:
            self._close_socket()
            return False, f"ffmpeg 실행 실패: {e}"
        self.started_at = S.time.time()
        for target in (self._read_video, self._watch, ):
            t = S.threading.Thread(target=target, daemon=True)
            t.start()
            self._threads.append(t)
        if self.has_audio:
            t = S.threading.Thread(target=self._accept_audio, daemon=True)
            t.start()
            self._threads.append(t)
        return True, ""

    # --- 읽기 -------------------------------------------------------------
    def _read_video(self):
        first = True
        try:
            while self._run:
                buf = self.proc.stdout.read(self.frame_bytes)
                if not buf or len(buf) < self.frame_bytes:
                    break
                if first:
                    # 첫 소리가 도착한 뒤에 첫 프레임을 내보낸다. ffmpeg는 첫
                    # 영상 프레임을 받은 뒤에야 소리 입력을 열기 때문에, 그냥
                    # 프레임부터 내보내면 첫 0.4초가 무음으로 채워지고 그만큼
                    # 화면과 소리가 어긋난 채로 재생된다(실측).
                    if self.has_audio:
                        deadline = S.time.monotonic() + 0.8
                        while self._run and S.time.monotonic() < deadline:
                            with self.cond:
                                if self.audio_buf:
                                    break
                            S.time.sleep(0.005)
                    first = False
                with self.cond:
                    while len(self.frames) >= self._frame_capacity() and self._run:
                        self.cond.wait(0.2)
                    self.frames.append(buf)
                    self.cond.notify_all()
        except Exception:
            pass
        finally:
            with self.cond:
                self.eof = True
                self.cond.notify_all()

    def _accept_audio(self):
        try:
            conn, _ = self._srv.accept()
            conn.settimeout(5)
            self._conn = conn
            self._audio_conns.append(conn)
            limit = S.AUDIO_RATE * 4 * 4       # 4초치까지만 쌓는다
            while self._run:
                try:
                    data = conn.recv(65536)
                except S.socket.timeout:
                    # 일시정지처럼 잠깐 소리가 멈춘 것뿐이다. 연결을 닫으면
                    # ffmpeg가 죽어 재생이 끊기므로 계속 기다린다.
                    continue
                if not data:
                    break
                with self.cond:
                    self.audio_buf += data
                    overflow = len(self.audio_buf) - limit
                    if overflow > 0:
                        del self.audio_buf[:overflow]
                        # v2.3.12: 밀려서 버린 소리 양을 누적한다(소리가 앞서가는 정도 계측)
                        self._audio_dropped_bytes += overflow
                    self.cond.notify_all()
        except Exception:
            pass
        finally:
            try:
                if self._conn:
                    self._conn.close()
            except OSError:
                pass

    def _watch(self):
        tail = []
        try:
            for line in self.proc.stderr:
                line = line.decode("utf-8", "replace").rstrip()
                if not line:
                    continue
                tail.append(line)
                tail = tail[-20:]
        except Exception:
            pass
        with self.lock:
            self.stderr_tail = tail
            self.error = tail[-1] if tail else ""

    # --- 소비 -------------------------------------------------------------
    def take_frame(self, timeout=0.02):
        # 소리 스레드도 같은 조건변수를 notify하므로 한 번 깨어났다고
        # 프레임이 있는 것은 아니다. 정해진 시간까지 다시 기다린다.
        deadline = S.time.monotonic() + max(0.0, timeout)
        with self.cond:
            while not self.frames and not self.eof:
                left = deadline - S.time.monotonic()
                if left <= 0:
                    break
                self.cond.wait(min(0.2, left))
            if self.frames:
                frame = self.frames.popleft()
                self.cond.notify_all()
                return frame
        return None

    # --- 오디오 딜레이 보정·계측 (v2.3.12) --------------------------------
    def _sync_audio_delay_locked(self):
        """설정의 오디오 딜레이(ms)를 디코더 상태로 반영한다(self.cond 안에서).

        0ms면 상태가 모두 0이라 소리 바이트가 예전과 똑같다.
        양수: 스트림 앞에 그만큼 무음을 채워 소리를 늦춘다(지연).
        음수: 스트림 앞에서 그만큼 버려 소리를 앞당긴다.
        """
        target = S.clamp_audio_delay_ms(S.current_audio_delay_ms())
        ready = getattr(self, "_audio_delay_ready", False)
        cur = getattr(self, "_audio_delay_ms", 0)
        if ready and target == cur:
            return
        changed = ready and target != cur
        self._audio_delay_ms = target
        self._audio_delay_ready = True
        # 48kHz s16 스테레오: 1ms = 48샘플 = 192바이트
        nbytes = abs(target) * S.AUDIO_RATE * S.AUDIO_BYTES_PER_SAMPLE // 1000
        self._audio_delay_prime = nbytes if target > 0 else 0
        self._audio_delay_skip = nbytes if target < 0 else 0
        if changed or not ready:
            # 처음 맞출 때(또는 재생 도중 값을 바꿨을 때) 예전 오차 보정분은 버린다.
            self._audio_late = 0

    def _frame_capacity(self):
        """프레임 버퍼 한도. 음수 딜레이(소리 앞당김)일 때만 큼직하게 늘린다.

        소리를 앞당기려면 그 뒤의 소리가 벌써 디코딩돼 audio_buf에 있어야
        하는데, ffmpeg는 영상 파이프(프레임 큐)가 차면 멈춘다. 그래서 음수
        딜레이일 때만 |ms|만큼의 프레임 + 1을 더 읽게 둔다. 0·양수는 기존
        buffer_max 그대로다.
        """
        if self._audio_delay_ms >= 0:
            return self.buffer_max
        try:
            num, den = self.std["num"], self.std["den"]
            extra = (abs(self._audio_delay_ms) * num + 1000 * den - 1) // (1000 * den) + 1
        except (KeyError, TypeError, ZeroDivisionError):
            return self.buffer_max
        return self.buffer_max + int(extra)

    def audio_stats(self):
        """립싱크 계측값(오디오 지연 보정·밀림·드롭).

        av_offset_ms 부호: + = 오디오가 영상보다 늦음(뒤처짐), − = 빠름(앞섬).
          = audio_late_ms(무음으로 때운 만큼 늦음)
            − audio_dropped_ms(밀려 버린 만큼 빠름) + audio_delay_ms(수동 보정)
        """
        with self.cond:
            late_bytes = int(getattr(self, "_audio_late", 0))
            dropped_bytes = int(getattr(self, "_audio_dropped_bytes", 0))
            delay_ms = int(getattr(self, "_audio_delay_ms", 0))
            buffered = len(self.audio_buf)
            queued = len(self.frames)
        bpm = S.AUDIO_RATE * S.AUDIO_BYTES_PER_SAMPLE / 1000.0   # 192바이트/ms
        late_ms = round(late_bytes / bpm, 1)
        dropped_ms = round(dropped_bytes / bpm, 1)
        return {"audio_delay_ms": delay_ms,
                "audio_late_bytes": late_bytes,
                "audio_late_ms": late_ms,
                "audio_dropped_bytes": dropped_bytes,
                "audio_dropped_ms": dropped_ms,
                "av_offset_ms": round(late_ms - dropped_ms + delay_ms, 1),
                "audio_buffered_ms": round(buffered / bpm, 1),
                "frames_queued": queued}

    def take_audio(self, samples, timeout=0.025):
        """프레임에 맞는 소리를 꺼낸다. 모자라면 잠깐 기다린다.

        모자란 만큼 무음을 끼워 넣으면 그만큼 소리가 화면보다 늦어진 채
        계속 재생된다(립싱크 드리프트의 주범). 소리 스레드가 곧 채워
        주므로 한 프레임 시간 안에서 기다리는 쪽이 맞다.
        """
        need = samples * 4               # 스테레오 s16 = 4바이트/샘플
        deadline = S.time.monotonic() + max(0.0, timeout)
        with self.cond:
            # v2.3.12: 오디오 딜레이(±ms) 반영. 0ms면 prime·skip이 늘 0이라
            # 아래 계산은 예전(need를 그대로 꺼냄)과 바이트까지 같다.
            self._sync_audio_delay_locked()
            prime = min(self._audio_delay_prime, need)
            self._audio_delay_prime -= prime
            real_need = need - prime
            skip = self._audio_delay_skip
            # 앞서 무음으로 때운 분량이 뒤늦게 도착했으면 버려 화면과 다시 맞춘다
            late = min(self._audio_late, len(self.audio_buf))
            if late:
                del self.audio_buf[:late]
                self._audio_late -= late
            if real_need > 0:
                while (len(self.audio_buf) < skip + real_need and not self.eof
                       and self._run):
                    left = deadline - S.time.monotonic()
                    if left <= 0:
                        break
                    self.cond.wait(min(0.01, left))
                if skip:
                    cut = min(skip, len(self.audio_buf))
                    del self.audio_buf[:cut]
                    self._audio_delay_skip -= cut
                    skip -= cut
                data = bytes(self.audio_buf[:real_need])
                del self.audio_buf[:real_need]
                if len(data) < real_need:
                    if not self.eof and not skip:
                        # 아직 앞당김(skip)을 다 채우지 못한 구간은 보정하지 않는다
                        self._audio_late += real_need - len(data)
                    data += b"\x00" * (real_need - len(data))
            else:
                data = b""
            if prime:
                data = b"\x00" * prime + data
        return data

    def clear_audio(self):
        with self.cond:
            self.audio_buf = bytearray()
            self._audio_late = 0

    def flush(self):
        """클립 전환 시 영상 큐·오디오 버퍼를 비운다 (이전 클립 잔류 방지)."""
        with self.cond:
            self.frames.clear()
            self.audio_buf = bytearray()
            self._audio_late = 0
            # 새 스트림의 시작이므로 딜레이 보정(무음 채움/앞당김)을 다시 무장한다
            self._audio_delay_ready = False
            self._sync_audio_delay_locked()
            self.cond.notify_all()

    @property
    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def _close_socket(self):
        for obj in (self._conn, self._srv):
            S._close_conn(obj)
        self._conn = self._srv = None

    def stop(self):
        self._run = False
        proc, self.proc = self.proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass
        self._close_socket()
        with self.cond:
            self.frames.clear()
            self.eof = True
            self.cond.notify_all()


def clip_decoder_args(path, start=0.0, end=None):
    """클립을 프레임 단위로 읽는 ffmpeg 입력 인자 (구간 시작·끝 반영).

    디코더 스레드는 2개로 묶는다. PGM·PVW 두 엔진이 동시에 떠 있는 구조라
    스레드를 코어 수만큼 다 쓰면 프로세스가 많아질 때 디코더 생성이
    실패할 수 있다 (실측: 스레드 한도에 걸리면 'Resource temporarily
    unavailable'로 첫 프레임을 못 읽는다). 1080i 29.97fps 재생에는 2개로 충분하다.
    """
    args = ["-threads", "2"]
    if start and start > 0.02:
        args += ["-ss", f"{start:.3f}"]
    if end is not None and end > start:
        # -t는 입력 쪽에 둔다. 출력 쪽(-i 뒤)에 두면 첫 출력(영상)에만
        # 걸려 소리 출력은 클립 끝까지 계속 디코딩되고, ffmpeg가 끝나지
        # 않아 fps 필터 마지막 프레임 방출(EOF)이 늦어진다. trimEnd가
        # 있는 항목이 끝 지점에서 약 2초 멈추던 원인이다 (실측).
        # 입력 쪽 -t는 영상·소리를 함께 끊어 90프레임·소리 3.0초처럼
        # 구간 길이와 정확히 맞는다.
        args += ["-t", f"{max(0.04, end - start):.3f}"]
    args += ["-i", str(path)]
    return args


def _decoder_audio_stats(dec=None):
    """디코더의 립싱크 계측값. 디코더가 없거나 계측이 안 되면 0으로 채운다."""
    if dec is not None:
        fn = getattr(dec, "audio_stats", None)
        if callable(fn):
            try:
                return fn()
            except Exception:
                pass
    return {"audio_delay_ms": S.clamp_audio_delay_ms(S.current_audio_delay_ms()),
            "audio_late_bytes": 0, "audio_late_ms": 0.0,
            "audio_dropped_bytes": 0, "audio_dropped_ms": 0.0,
            "av_offset_ms": 0.0, "audio_buffered_ms": 0.0, "frames_queued": 0}
