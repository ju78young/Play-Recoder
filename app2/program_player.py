"""프로그램 재생 엔진 — ProgramPlayer(타임라인·시계·A/B 디코더·2×2 상태 머신) (v2.4.2 #20: server.py 에서 분리).

server.py 전역(PROGRAM_OUT·PVW_OUT·MONITOR·HYPERDECKS·load_settings·broadcast_state 등)과
다른 app2 모듈의 이름(RawDecoder·ProgramOut…)은 ``S.<이름>`` 으로 호출 시점에 읽는다.
PROGRAM = ProgramPlayer() 싱글턴은 server.py 가 만든다.
"""
from ._server_ns import S
class ProgramPlayer:
    """서버가 재생 상태(타임라인)를 소유한다.

    브라우저는 조작기일 뿐이라 브라우저를 닫아도 송출은 계속되고, 다시 열면
    현재 상태를 그대로 받아 간다. 프레임은 29.97fps 시계로 만들어
    ProgramBus에 올리고, 덱링크·미리보기·모니터가 각자 가져간다.
    """

    def __init__(self):
        self.lock = S.threading.RLock()
        self.items = []
        self.current = -1
        self._held_item = None  # v2.4.2: PGM 에 올라간 채 목록에서 빠진 항목 (다음 전환까지 유지)
        self.mode = "stop"      # stop / standby / play / pause / end-hold
        # v2.1 단일 엔진: 재생/뉴스 모드 분기를 없앴다. PVW 큐잉·TAKE는
        # 항상 가능하고, 끝나고 어떻게 할지는 항목별 end_action
        # (NEXT=연속 / HOLD=다음 첫 화면 대기)이 정한다.
        # play_mode는 옛 화면·설정 호환용으로만 남긴다 (값은 쓰지 않는다).
        self.play_mode = "news"
        self._epoch = 0            # 세대 토큰: 비동기 큐잉 결과 폐기 판정
        self._cmd_token = 0        # 사용자 조작(재생·정지·이동 등) 세대 토큰
        self._frame_idx = 0        # 지금 클립에서 내보낸 프레임 수
        self._sent_samples = 0     # 지금 클립에서 내보낸 오디오 샘플 누적
        self.position = 0       # 현재 클립 시작 기준 프레임
        self.loop = "off"       # off / all / one
        self.alert = {}
        self._alert_seq = 0
        self._alert_last = None     # (text, monotonic) — 같은 경고 반복 방지 (v2.3.1)
        self.std = S.program_standard()
        self.bus = S.ProgramBus()          # PGM(3번 출력)으로 나가는 프레임
        self.pvw_bus = S.ProgramBus()      # PVW(4번 출력)으로 나가는 프레임
        self.decoders = {"A": None, "B": None}
        self.active = "A"                # 지금 PGM 역할을 맡은 엔진
        # --- 스위처(PGM/PVW) 상태 -------------------------------------
        # 엔진 A·B 중 하나가 PGM, 다른 하나가 PVW 역할을 맡는다.
        # TAKE는 두 엔진의 역할(active)만 바꾸므로 출력 포트는 그대로다.
        self.pvw_index = -1              # PVW에 세워 둔 항목 번호
        self.pvw_ready = False           # 첫 화면 디코딩까지 끝나 TAKE 가능
        self.pvw_pending = False         # 지금 PVW 첫 화면을 준비하는 중
        self.pvw_hold = None             # PVW에 보여 줄 첫 화면 스틸
        self.pvw_shown = None            # PVW 출력에 마지막으로 내보낸 화면(무블랙 유지)
        self.pvw_path = ""               # PVW에 세운 항목 경로 (목록이 바뀌었는지 확인)
        self.pvw_live = False            # PVW가 실시간 SDI 입력(하이퍼덱 1)인가
        self.pvw_error = ""
        self.pvw_token = 0                # 준비 작업 무효화 번호
        self._pvw_epoch = 0               # PVW 준비 작업 세대 (조작 세대 _epoch 와 분리)
        self.pgm_peak = 0.0               # PGM 오디오 레벨(0~1)
        self.pgm_peak_db = [-60.0, -60.0]  # PGM peak dBFS [L, R]
        self.rec_peak_db = [-60.0, -60.0]  # REC 입력(하이퍼덱) peak dBFS
        self.pgm_peak_hold_db = [-60.0, -60.0]  # 미터 표시용 peak-hold(천천히 감소)
        self._last_audio = b""            # TAKE 순간 크로스페이드용 직전 소리
        self._take_fade = False           # 다음 틱 소리에 크로스페이드를 건다
        # TAKE가 PVW 디코더에서 꺼낸 첫 프레임·첫 소리. 버리지 않고 다음 틱에
        # 그대로 내보낸다 (예전에는 33ms 한 프레임만큼 소리가 빠졌다).
        self._take_pack = None
        self.tally_enabled = False        # 탈리 신호는 받지 않는다
        self.manual_hold = None      # 수동 넘김(None=설정에서 읽음)
        self.hold_pending = -1       # 수동 넘김 대기 중인 다음 항목
        self.preload_idx = -1
        self._preload_token = 0
        self._preload_thread = None
        self.hold = None
        self.frames_out = 0
        self.dropped = 0
        self._clock_run = False
        self._clock_thread = None
        self._clock_gen = 0
        self._state_seq = 0
        self._tick_n = 0
        self._start_time = 0.0
        self._preview_clients = 0
        # 프레임 처리 지연 계측(한 틱 만들기 시작→PGM 버스 게시까지, ms)
        self._proc_lat = {"last_ms": 0.0, "avg_ms": 0.0, "max_ms": 0.0, "samples": 0}

    # --- 상태 -------------------------------------------------------------
    def current_item(self):
        with self.lock:
            if 0 <= self.current < len(self.items):
                return self.items[self.current]
            if self._held_item is not None:
                return self._held_item
            return None

    def item_frames(self, item):
        if not item:
            return 1
        std = self.std
        if S.is_live_item(item):
            # 하이퍼덱 1 SDI 입력처럼 실시간으로 흘러오는 항목은 스스로 끝나지 않는다
            return int(12 * 3600 * std["num"] / std["den"])
        start, end = self._trim(item)
        dur = max(0.04, end - start) if end else 0.0
        return max(1, int(round(dur * std["num"] / std["den"])))

    def _trim(self, item):
        start = max(0.0, float(item.get("trimStart") or 0))
        end = item.get("trimEnd")
        try:
            end = float(end) if end not in (None, "") else None
        except (TypeError, ValueError):
            end = None
        dur = float(item.get("duration") or 0)
        if end is None and dur:
            end = dur
        if end is not None and end <= start + 0.05:
            end = None
        return start, end

    def _playable(self, i):
        if not (0 <= i < len(self.items)):
            return False
        it = self.items[i]
        if it.get("excluded"):
            return False
        # v2.3.9: E-VCR 빈 슬롯(클립 미지정)은 자리만 지키고 재생 대상이 아니다
        if it.get("empty") and not it.get("path") and not S.is_live_item(it):
            return False
        return True

    def next_playable(self, frm):
        for i in range(frm + 1, len(self.items)):
            if self._playable(i):
                return i
        return None

    def prev_playable(self, frm):
        for i in range(min(frm - 1, len(self.items) - 1), -1, -1):
            if self._playable(i):
                return i
        return None

    def first_playable(self):
        for i in range(len(self.items)):
            if self._playable(i):
                return i
        return None

    def status(self):
        with self.lock:
            play_mode = self.play_mode
            item = self.current_item()
            nxt = None
            idx = self.next_playable(self.current)
            if idx is not None:
                nxt = self.items[idx]
            pv_item = (self.items[self.pvw_index]
                       if 0 <= self.pvw_index < len(self.items) else None)
            std = self.std
            remain = 0.0
            total = 0.0
            if item and S.is_live_item(item):
                # 실시간 입력은 길이가 없다 (화면에 LIVE로 표시)
                total = remain = 0.0
            elif item:
                total = self.item_frames(item) * std["den"] / std["num"]
                remain = max(0.0, total - self.position * std["den"] / std["num"])
            out_st = S.PROGRAM_OUT.status()
            sdi_on = bool(S.PROGRAM_OUT.running)   # 덱링크 출력 ON/OFF 게이트(물리 SDI 송출)
            # v2.3.12: 립싱크 계측값(현재 PGM 디코더 기준). 고정 오프셋과 전환 직후
            # 밀림을 구분하는 데 쓴다. av_offset_ms +=오디오가 늦음, −=빠름.
            lipsync = S._decoder_audio_stats(self.decoders.get(self.active))
            result = {
                "mode": self.mode,
                "play_mode": play_mode,
                "ffmpeg": S.ffmpeg_status(),
                "current": self.current,
                "item": item.get("name") if item else "",
                "path": item.get("path") if item else "",
                "position": (0.0 if S.is_live_item(item)
                             else round(self.position * std["den"] / std["num"], 3)),
                "duration": round(total, 3),
                "remain": round(remain, 3),
                "next": nxt.get("name") if nxt else "",
                "loop": self.loop,
                "standard": S.load_settings().get("program_standard",
                                                S.DEFAULT_STANDARD),
                "standard_label": std.get("label", ""),
                # onair = 옛 이름 호환. 단일 엔진(v2.4.3)에서는 SDI 게이트 상태만 뜻한다.
                "onair": sdi_on,
                "sdi_on": sdi_on,
                "onair_hardware": bool(sdi_on and out_st.get("hardware")),
                "preview_only": bool(sdi_on and not out_st.get("hardware")),
                "alert": dict(self.alert) if self.alert else {},
                "frames_out": self.frames_out,
                "dropped": self.dropped,
                "preview_clients": self._preview_clients,
                "latency": {"frame_process_ms": self._proc_lat["last_ms"],
                            "frame_process_avg_ms": self._proc_lat["avg_ms"],
                            "frame_process_max_ms": self._proc_lat["max_ms"],
                            "samples": self._proc_lat["samples"],
                            "output_wait_ms": out_st.get("latency", {}).get("wait_avg_ms", 0.0),
                            "output_latency_ms": out_st.get("latency", {}).get("latency_avg_ms", 0.0)},
                "preview": {"clients": self._preview_clients,
                            "pgm_feed": S.PROGRAM_FEED.status(),
                            "pvw_feed": S.PVW_FEED.status()},
                "output": out_st,
                "outputs": {"pgm": out_st,
                            "pvw": S.PVW_OUT.status()},
                "monitor": S.MONITOR.status(),
                "total_items": len(self.items),
                # --- 스위처 상태 ---
                "pgm_engine": self.active,
                "pvw_engine": self.other_slot(),
                "pgm_index": self.current,
                "pvw_index": self.pvw_index,
                "pgm_item": item.get("name") if item else "",
                "pvw_item": pv_item.get("name") if pv_item else "",
                "pvw_path": pv_item.get("path") if pv_item else "",
                "pvw_ready": bool(self.pvw_ready),
                "pvw_pending": bool(self.pvw_pending),
                "pvw_error": self.pvw_error,
                "pvw_live": bool(self.pvw_live),
                "live": S.is_live_item(item),
                "tally": False,
                "pgm_peak": round(self.pgm_peak, 4),
                "pgm_peak_db": list(self.pgm_peak_db),
                "rec_peak_db": list(self.rec_peak_db),
                # v2.3.12 립싱크 계측 (상세는 lipsync, 자주 보는 값은 맨 위 필드로)
                "av_offset_ms": lipsync["av_offset_ms"],
                "audio_late_ms": lipsync["audio_late_ms"],
                "audio_dropped_bytes": lipsync["audio_dropped_bytes"],
                "audio_delay_ms": lipsync["audio_delay_ms"],
                "lipsync": lipsync,
                "manual_hold": self._manual_hold_enabled(),
                "hold_pending": self.hold_pending,
                "hold_pending_name": (self.items[self.hold_pending].get("name", "")
                                      if 0 <= self.hold_pending < len(self.items)
                                      else ""),
                # v2.4.0 2×2: 전체 홀드(Hold ON)=True / 전체 연속(Hold OFF)=False
                "hold_mode": self._hold_mode_locked(),
                "engine": "single",
                "epoch": self._epoch,
            }
        # v2.3.5: broadcast는 PROGRAM.lock 밖에서 읽는다 (잠금 순서 역전 방지)
        # v2.4.2 #20: broadcast_state 는 server.py 에 있으므로 S 프록시로 호출 시점에 찾는다.
        result["broadcast"] = S.broadcast_state()
        return result

    def meter(self):
        """PGM 오디오 레벨만 가볍게 돌려준다 (화면 미터 0.1초 폴링용).

        값은 실제 PGM으로 나가는 PCM에서 잰 것이라, 미터가 안 떠도
        송출 소리 자체와는 무관하다(표시 문제와 송출 문제를 분리).
        재생 중이 아니면 -60으로 내려 표시가 멈춘 채 남지 않게 한다.
        """
        with self.lock:
            live = self.mode == "play"
            return {"onair": bool(S.PROGRAM_OUT.running),
                    "sdi_on": bool(S.PROGRAM_OUT.running),
                    "mode": self.mode,
                    "pgm_peak_db": (list(self.pgm_peak_hold_db) if live
                                    else [-60.0, -60.0]),
                    "rec_peak_db": (list(self.rec_peak_db) if live
                                    else [-60.0, -60.0])}

    def _set_alert(self, text):
        if not text:
            return
        with self.lock:
            # v2.3.1: 같은 경고를 10초 안에 또 보내지 않는다 — 화면 경고음(알람)이
            # 반복해서 울리던 문제 방지
            now = S.time.monotonic()
            last = getattr(self, "_alert_last", None)
            if last and last[0] == text and now - last[1] < 10.0:
                return
            self._alert_last = (text, now)
            self._alert_seq += 1
            self.alert = {"id": self._alert_seq, "text": text}
        S.log_event("program", "경고: " + text)

    # --- 스위처(PGM/PVW) --------------------------------------------------
    def _next_epoch(self):
        """상태 변경 명령마다 세대를 올린다. 옛 비동기 작업은 결과를 버린다."""
        with self.lock:
            self._epoch += 1
            return self._epoch

    def _next_cmd_epoch(self):
        """사용자 조작(재생·정지·모드 이동 등)마다 조작 세대와 비동기 세대를 올린다.

        PVW 예약(cue_pvw)이 올리는 비동기 세대와 구분해야, PVW 준비가
        조작 세대를 올려 진행 중인 재생 시작을 잘못 취소하지 않는다.
        """
        with self.lock:
            self._cmd_token += 1
            self._epoch += 1
            return self._cmd_token

    def _next_pvw_epoch(self):
        """PVW 준비 작업 세대를 올린다.

        조작 세대(_epoch)와 따로 둬서 pause·탐색 같은 명령이 준비 중인 PVW
        작업을 취소하지 않게 한다 (v2.4.3).
        """
        with self.lock:
            self._pvw_epoch += 1
            return self._pvw_epoch

    def _flush_transition_locked(self):
        """클립 시작·전환 시 누적 카운터를 초기화한다 (버퍼 flush와 한 세트)."""
        self._frame_idx = 0
        self._sent_samples = 0

    def set_play_mode(self, mode):
        """옛 재생/뉴스 모드 전환 API 호환용. v2.1은 단일 엔진이라
        모드를 바꾸지 않고 재생도 끊지 않는다. 미리보기 보기 방식
        (PVW+PGM / PGM만)은 화면 쪽 설정이다.

        모드를 바꿀 때는 이전 모드에서 진행 중이던 비동기 준비(PVW·프리로드)를
        정리하고 새 세대로 다시 준비한다 (두 모드가 동시에 재생·소리내지 않는다).
        """
        mode = (mode or "").strip().lower()
        if mode not in ("news", "simple"):
            return False, "모드는 news 또는 simple입니다."
        with self.lock:
            self.play_mode = mode
            self._epoch += 1         # 이전 모드의 비동기 PVW/프리로드 결과 폐기
            if self.pvw_pending:
                self._clear_pvw_locked()
            self._preload_token += 1
            self.preload_idx = -1
        self._cue_pvw_async()
        return True, ("단일 엔진: 항목별 Hold/연속으로 운용합니다. "
                      "PVW·TAKE는 항상 쓸 수 있습니다.")

    def other_slot(self):
        """지금 PVW 역할을 맡은 엔진 이름."""
        with self.lock:
            return "B" if self.active == "A" else "A"

    def _next_for_pvw(self, frm=None):
        """PVW에 세울 '다음 항목'. 없으면 루프(전체)일 때 첫 항목."""
        with self.lock:
            base = self.current if frm is None else frm
            nxt = self.next_playable(base)
            if nxt is None and self.loop == "all":
                first = self.first_playable()
                if first is not None and first != base:
                    return first
            return nxt

    def cue_pvw(self, index=None, epoch=None, retry=False):
        """PVW 엔진에 다음 항목을 열어 첫 프레임에서 세워 둔다(재생은 안 함).

        - PVW 소리는 무음이다 (PGM에서만 소리를 낸다).
        - PGM과 같은 화면을 PVW에 세우지 않는다(같은 화면 동시 출력 금지).
        - 준비는 작업 스레드에서 한다(ffprobe+ffmpeg 시작에 100ms 이상 걸린다).
        - epoch: 예약 당시의 PVW 세대. 그 사이 새 예약·초기화가 있으면 버린다.
        - retry: 실패 뒤 한 번 더 시도하는 예약인가 (재시도는 한 번만).
        """
        with self.lock:
            if epoch is not None and epoch != self._pvw_epoch:
                return False, "이전 작업이 취소되어 PVW를 세우지 않았습니다."
            if not self.items:
                self._clear_pvw_locked()
                return False, "PVW에 세울 항목이 없습니다."
            if index is None:
                index = self._next_for_pvw()
            if index is None or not (0 <= index < len(self.items)):
                self._clear_pvw_locked()
                return False, "PVW에 세울 다음 항목이 없습니다."
            index = int(index)
            if not self._playable(index):
                return False, "재생에서 제외된 항목은 PVW에 세울 수 없습니다."
            if index == self.current and self.mode != "stop":
                return False, ("PGM과 같은 항목은 PVW에 세울 수 없습니다 "
                               "(같은 화면 동시 출력 금지).")
            if self.pvw_index == index and self.pvw_ready:
                return True, (f"PVW {index + 1}번 {self.items[index]['name']} "
                              "스탠바이 완료")
            if self.pvw_index == index and self.pvw_pending:
                return True, "PVW 첫 화면을 준비하는 중입니다."
            self.pvw_token += 1
            token = self.pvw_token
            epoch = self._next_pvw_epoch()
            self.pvw_index = index
            # v2.4.3: 예약 즉시 경로를 맞춰 둔다 — 준비 중에 load() 가 와도
            # '다른 항목'으로 오탐해 PVW 를 지우지 않게.
            self.pvw_path = self.items[index].get("path", "")
            self.pvw_ready = False
            self.pvw_pending = True
            self.pvw_hold = None
            self.pvw_error = ""
            slot = self.other_slot()
            std = self.std
            item = dict(self.items[index])
        t = S.threading.Thread(target=self._pvw_worker,
                             args=(index, slot, token, std, item, epoch, retry),
                             daemon=True, name="pvw-cue")
        t.start()
        return True, f"PVW {index + 1}번 {item['name']} 준비 중"

    def cue_first_pvw_if_idle(self):
        """v2.4.4: 덱링크 출력 OFF→ON 순간 — PGM 이 비어 있는 초기 대기 상태면
        '무조건 첫 항목'을 PVW 에 스탠바이한다.

        - 반환 True: 처리함(재생 가능한 첫 항목(빈 슬롯·제외 건너뜀)을 PVW 에 셈,
          또는 세울 항목이 없어 대기 없음 유지).
        - 반환 False: PGM 이 이미 항목을 들고 있음(재생 play·스탠바이 standby·
          일시정지 pause·종료 홀드 end-hold). 이때는 기존 '다음 항목' 규칙을 지킨다.
          재생 중인 PGM·PVW 세대는 건드리지 않는다.
        """
        with self.lock:
            if not self.items:
                return True
            engaged = (self.mode != "stop" and 0 <= self.current < len(self.items)
                       and self._playable(self.current))
            if engaged:
                return False
            first = self.first_playable()
            if first is None:
                # 빈 슬롯·제외뿐이라 세울 항목이 없다 — 오류 없이 대기 없음
                self._clear_pvw_locked()
                return True
        self.cue_pvw(first)
        return True

    def _clear_pvw_locked(self):
        self.pvw_token += 1
        self._pvw_epoch += 1
        self.pvw_index = -1
        self.pvw_ready = False
        self.pvw_pending = False
        self.pvw_hold = None
        self.pvw_path = ""
        self.pvw_live = False
        self.pvw_error = ""

    def _pvw_worker(self, index, slot, token, std, item, epoch=None, retried=False):
        """PVW 항목의 디코더를 열고 첫 프레임을 받아 둔다 (세로 막지 않게)."""
        def _stale():
            return (token != self.pvw_token or self.pvw_index != index
                    or (epoch is not None and epoch != self._pvw_epoch))

        def _discard_if_stale(stop_dec=True):
            """무효화된 작업 정리. 이 작업이 맡고 있던 '준비 중' 표시가 남았으면
            지우고 다시 예약한다 (정지·모드 전환 뒤에도 PVW 스탠바이 유지)."""
            if stop_dec and dec is not None:
                try:
                    dec.stop()
                except Exception:
                    pass
            with self.lock:
                restart = (token == self.pvw_token and self.pvw_index == index
                           and self.pvw_pending)
                if restart:
                    self.pvw_pending = False
                    self.pvw_ready = False
                    self.pvw_error = ""
            if restart:
                self._cue_pvw_async(force=True)

        def _claim_retry():
            """v2.4.3(F7): 실패·타임아웃이면 아직 유효한 작업일 때 한 번만 다시 시도한다."""
            with self.lock:
                if retried or _stale() or not self.pvw_pending:
                    return False
                self._clear_pvw_locked()
                return True

        try:
            _it, dec = self._build_decoder(index, 0, slot, item=item, std=std)
            if dec is None:
                raise RuntimeError("디코더를 만들지 못했습니다")
            ok, err = dec.start()
        except Exception as e:
            ok, dec, err = False, None, str(e)
        if not ok:
            stale = _stale()
            if not stale and _claim_retry():
                self._cue_pvw_async(index=index, force=True, retry=True)
                return
            with self.lock:
                if not stale:
                    self.pvw_ready = False
                    self.pvw_pending = False
                    self.pvw_error = err or "PVW 준비 실패"
            if stale:
                _discard_if_stale(stop_dec=False)
            else:
                self._set_alert(f"{item.get('name', '')} PVW 준비 실패: {err}")
            return
        # 기다리는 사이 새 예약·초기화가 있으면 이 결과는 버린다
        with self.lock:
            pre_stale = _stale()
        if pre_stale:
            _discard_if_stale(stop_dec=True)
            return
        first = dec.take_frame(4.0)
        with self.lock:
            stale = _stale()
        if stale:
            _discard_if_stale(stop_dec=True)
            return
        if first is None and not S.is_live_item(item):
            # v2.4.3(F7): 첫 프레임 타임아웃은 한 번 다시 시도한다.
            if _claim_retry():
                try:
                    dec.stop()
                except Exception:
                    pass
                self._cue_pvw_async(index=index, force=True, retry=True)
                return
        with self.lock:
            stale = _stale()
            old = None
            if not stale:
                old = self.decoders.get(slot)
                self.decoders[slot] = dec
                self.pvw_hold = first
                self.pvw_path = item.get("path", "")
                self.pvw_ready = first is not None or S.is_live_item(item)
                self.pvw_pending = False
                self.pvw_live = S.is_live_item(item)
                if first is None:
                    self.pvw_error = ("첫 화면을 읽지 못했습니다"
                                      + (f": {dec.error[:120]}" if dec.error else ""))
        if stale:
            _discard_if_stale(stop_dec=True)
            return
        if old is not None and old is not dec:
            old.stop()
        if S.is_live_item(item):
            # 2번 SDI 입력을 열어 두었으니 덱을 그 클립 첫 화면에서 세운다 (TCP 9993)
            try:
                S.HYPERDECKS.cue_for_preview(1, item.get("clip") or item.get("name"))
            except Exception as e:
                self._set_alert(f"하이퍼덱 1 큐잉 실패: {e}")

    def _cue_pvw_async(self, index=None, force=False, retry=False):
        # v2.4.3 단일 엔진: 덱링크 출력(물리 SDI)과 무관하게, 항목이 있고 현재 항목이
        # 유효하면(재생 중이거나 고른 항목이 있으면) 언제나 PVW 를 예약한다.
        # 아무것도 안 고른 정지 상태(현재 항목 없음)일 때만 미룬다.
        if not force:
            with self.lock:
                active = ((self.mode != "stop") or self.current >= 0) and bool(self.items)
            if not active:
                return
        with self.lock:
            epoch = self._pvw_epoch
        def run():
            # 큐에 있는 사이 새 예약·초기화가 있었으면 버린다 (그 예약이 맡는다)
            with self.lock:
                stale = (self._pvw_epoch != epoch)
            if stale:
                return
            try:
                self.cue_pvw(index, epoch=epoch, retry=retry)
            except Exception as e:
                self._set_alert(f"PVW 준비 오류: {e}")
        S.threading.Thread(target=run, daemon=True, name="pvw-cue-bg").start()

    def _pvw_pack(self, std, samples):
        """PVW 출력에 보낼 한 프레임. 준비 중에도 마지막 화면을 계속 내보내
        신호가 끊기는(무신호) 일이 없다. 소리는 언제나 무음.

        세울 다음 항목이 없으면 PGM과 같은 화면을 4번에 내보내지 않도록
        블랙을 낸다 (같은 화면 동시 출력 금지). 새 항목을 준비하는 짧은
        동안만 직전 스틸을 유지한다.
        """
        with self.lock:
            live = self.pvw_live and self.pvw_index >= 0
            dec = self.decoders.get(self.other_slot()) if live else None
        if live and dec is not None:
            fresh = dec.take_frame(0)
            if fresh is not None:
                with self.lock:
                    self.pvw_hold = fresh
                    self.pvw_ready = True
        with self.lock:
            if self.pvw_ready and self.pvw_hold is not None:
                frame = self.pvw_hold
                self.pvw_shown = frame
            elif self.pvw_pending and self.pvw_shown is not None:
                frame = self.pvw_shown
            else:
                frame = self._black(std)
        return frame, S.silence(samples)

    def _black(self, std):
        return S.PROGRAM_BLACK.setdefault(id(std), S._black_frame(std))

    def take(self):
        """TAKE: PVW에 대기 중인 항목을 PGM으로 올린다 (v2.4.0 2×2 규칙).

        - 전체 홀드(Hold ON): PGM 첫 화면에서 스탠바이(정지) — 자동 재생 금지.
          다음 Space(play)에서 재생을 시작하고 그다음 클립이 PVW에 선다.
        - 전체 연속(Hold OFF): 즉시 재생 + 그다음 클립이 PVW에 선다.
        - 덱링크 출력(스탠바이 ON/OFF)과는 무관하게 같은 규칙이다.
        출력 포트(3=PGM, 4=PVW)와 덱링크 프로세스는 그대로 두고 두 엔진의
        역할만 바꿔 끼운다 → 중간에 블랙·포맷 재동기가 없다. PVW는 바로
        그다음 항목의 첫 화면 준비를 시작하고, 그동안은 방금 올린 화면을
        스틸로 계속 내보낸다.
        """
        with self.lock:
            if not (self.pvw_ready and self.pvw_hold is not None
                    and 0 <= self.pvw_index < len(self.items)):
                return False, "다음 항목 준비 중입니다. PVW가 준비되면 다시 눌러 주세요."
            hold = self._hold_mode_locked()
        self._next_cmd_epoch()
        self._switch_to_pvw(outcome="standby" if hold else "play")
        with self.lock:
            name = (self.current_item() or {}).get("name", "")
            idx = self.current
        self.start_clock()
        # v2.3.13: cue_pgm()과 같이 force=True — 덱링크 출력이 꺼져 있어도 TAKE 뒤
        # 다음 항목이 PVW에 자동으로 선다.
        self._cue_pvw_async(force=True)
        if hold:
            return True, (f"TAKE: {idx + 1}번 {name} — PGM 첫 화면 스탠바이 "
                          f"(스페이스바로 재생)")
        return True, f"TAKE: {idx + 1}번 {name}을 PGM으로 올렸습니다."

    def _switch_to_pvw(self, in_tick=False, outcome="play"):
        """엔진 역할 바꿔 끼우기(TAKE의 본체). 프레임 시계 안에서도 불린다.

        outcome="standby"면 새 PGM 항목을 첫 화면에서 멈춰 스탠바이로 둔다
        (전체 홀드 Hold ON의 TAKE·자동 종료). 그 밖에는 바로 재생한다.
        """
        hold_out = (outcome == "standby")
        with self.lock:
            if not (self.pvw_ready and self.pvw_hold is not None
                    and 0 <= self.pvw_index < len(self.items)):
                return None
            new_slot = self.other_slot()
            old_slot = self.active
            old_idx = self.current
            new_dec = self.decoders.get(new_slot)
            old_dec = self.decoders.get(old_slot)
            frame = self.pvw_hold
            self.decoders[old_slot] = None
            self.active = new_slot
            self.current = self.pvw_index
            self._held_item = None
            self.position = 0 if hold_out else 1
            self.mode = "standby" if hold_out else "play"
            self.hold = frame
            self.pvw_shown = frame
            self.pvw_index = -1
            self.pvw_ready = False
            self.pvw_pending = True     # 곧바로 다시 세운다 (그 전까지 준비 없음)
            self.pvw_hold = None
            self.pvw_token += 1
            self._state_seq += 1
            samples = S.program_samples(self.std, max(1, self._tick_n + 1))
            audio = None
            if new_dec is not None:
                if hold_out:
                    # 첫 화면 1장 몫의 소리만 버린다 (재생 시작 때 영상과 짝이 맞는다)
                    new_dec.take_audio(S.program_samples(self.std, 1), timeout=0)
                else:
                    audio = new_dec.take_audio(samples)
            if not in_tick and not hold_out:
                # 시계 밖(버튼)에서 바꿨을 때는 다음 틱에서 크로스페이드
                self._take_fade = True
            if hold_out:
                # 첫 화면 정지 — 다음 틱에 소리·프레임을 다시 꺼내지 않는다
                self._take_pack = None
                self._take_fade = False
            else:
                # 꺼낸 첫 프레임·첫 소리를 다음 틱이 그대로 내보낸다 (버리지 않는다)
                self._take_pack = (frame, audio)
        if old_dec is not None:
            self._stop_async(old_dec)
        if audio is None:
            audio = S.silence(samples)
        # 하이퍼덱 항목이면 TAKE 순간 덱을 재생/정지한다 (영상은 이미 2번 입력으로 오고 있다)
        try:
            old_item = self.items[old_idx] if 0 <= old_idx < len(self.items) else None
            new_item = self.items[self.current] if 0 <= self.current < len(self.items) else None
            if S.is_live_item(old_item) and not S.is_live_item(new_item):
                S.HYPERDECKS.stop_after_pgm(1)
            if S.is_live_item(new_item):
                S.HYPERDECKS.play_for_pgm(1)
        except Exception:
            pass
        return frame, audio

    def _manual_next_standby(self):
        """수동 넘김 ON + Hold 항목에서 [다음]을 누른 경우.

        다음 아이템은 스탠바이(첫 화면 대기)까지만 넘기고 재생하지 않는다.
        재생은 스페이스바(▶ 재생)를 눌러야 시작된다. 해당 없으면 None을
        돌려줘 평소 동작(TAKE·바로 재생)을 하게 한다. 연속(next) 항목과
        수동 넘김 OFF에서는 평소대로 바로 넘어가 재생된다.
        """
        if not self._manual_hold_enabled():
            return None
        with self.lock:
            cur = self.current
            item = self.current_item()
            pending = self.hold_pending
            waiting = (self.mode == "end-hold" and self._playable(pending))
            pvw_idx = self.pvw_index
            pvw_ready = bool(self.pvw_ready and self._playable(pvw_idx)
                             and pvw_idx != cur)
            action = "hold" if self._hold_mode_locked() else "next"
            loop = self.loop
        if waiting:
            return self.manual_advance()
        if action != "hold":
            return None
        nxt = pvw_idx if pvw_ready else self.next_playable(cur)
        if nxt is None and loop == "all":
            first = self.first_playable()
            if first is not None and first != cur:
                nxt = first
        if nxt is None:
            return False, "스탠바이할 다음 항목이 없습니다."
        ok, msg = self.standby(nxt)
        if ok:
            msg = ("⏭ 다음 아이템 스탠바이: " + msg
                   + " 넘김만 됐습니다. 재생은 스페이스바를 누르세요.")
        return ok, msg

    def skip(self, target="pgm"):
        """스킵: PGM 현재 항목은 PVW로 TAKE하고, PVW 항목은 그다음 항목으로.

        단, 수동 넘김 ON + Hold 항목이면 다음 아이템 스탠바이까지만 하고
        재생하지 않는다 (_manual_next_standby).
        """
        target = (target or "pgm").lower()
        if target == "pvw":
            with self.lock:
                cur = self.pvw_index
            if cur < 0:
                return False, "PVW에 대기 중인 항목이 없습니다."
            nxt = self._next_for_pvw(cur)
            with self.lock:
                pgm = self.current
            if nxt is None or nxt == pgm:
                with self.lock:
                    self._clear_pvw_locked()
                return True, "PVW에 세울 다음 항목이 없어 PVW를 비웠습니다."
            ok, msg = self.cue_pvw(nxt)
            return True, "PVW 항목을 건너뛰었습니다. " + msg
        manual = self._manual_next_standby()
        if manual is not None:
            return manual
        with self.lock:
            ready = self.pvw_ready
        if ready:
            ok, msg = self.take()
            if ok:
                return True, "현재 항목을 건너뛰고 PVW 항목으로 전환했습니다."
        with self.lock:
            cur = self.current
        nxt = self._next_for_pvw(cur)
        if nxt is None:
            return False, "건너뛸 다음 항목이 없습니다."
        ok, msg = self.goto(nxt, 0, play=True)
        return ok, "현재 항목을 건너뛰었습니다. " + msg

    def adjust_length(self, index, delta):
        """항목 길이를 ±1초 조절한다. 재생 중에도 지금 위치를 유지한 채 즉시 반영."""
        try:
            delta = float(delta)
        except (TypeError, ValueError):
            return False, "바꿀 초를 숫자로 넣어 주세요."
        with self.lock:
            if not (0 <= index < len(self.items)):
                return False, "항목을 찾을 수 없습니다."
            item = self.items[index]
            start, end = self._trim(item)
            dur = float(item.get("duration") or 0)
            if end is None:
                end = dur or 0
            if end <= 0:
                return False, "파일 길이를 알 수 없어 조절할 수 없습니다."
            new_end = end + delta
            if dur:
                new_end = min(new_end, dur)
            new_end = max(new_end, start + 1.0)
            if dur and new_end >= dur - 0.01:
                item["trimEnd"] = None
            else:
                item["trimEnd"] = round(new_end, 3)
            total = self.item_frames(item)
            if index == self.current:
                if self.position >= total:
                    self.position = max(0, total - 1)
                self._state_seq += 1
                # 디코더를 다시 열지 않는다 (길이는 시간만 바꾼다)
            name = item["name"]
            adjusted = (item["trimEnd"] if item["trimEnd"] is not None
                        else dur)
        with self.lock:
            same_pvw = (index == self.pvw_index and self.pvw_ready)
            if same_pvw:
                self.pvw_token += 1
                self.pvw_index = -1
                self.pvw_ready = False
            need_cue = same_pvw or self.pvw_index < 0
        if need_cue:
            self._cue_pvw_async(index if same_pvw else None)
        return True, (f"{name} 길이를 {adjusted - start:.1f}초로 바꿨습니다 "
                      f"({delta:+.0f}초).")

    def seek_rel(self, delta):
        self._next_cmd_epoch()
        """±10초 감기: 지금 위치에서 더하고 뺀다 (처음으로 돌아가지 않는다)."""
        try:
            delta = float(delta)
        except (TypeError, ValueError):
            return False, "이동할 초를 숫자로 넣어 주세요."
        with self.lock:
            item = self.current_item()
            if item is None:
                return False, "재생 중인 항목이 없습니다."
            std = self.std
            fps = std["num"] / std["den"]
            total_frames = self.item_frames(item)
            total = total_frames / fps
            now = self.position / fps
            target = min(max(0.0, now + delta), max(0.0, total - 0.05))
            frame = int(round(target * fps))
            frame = max(0, min(frame, total_frames - 1))
            idx = self.current
            if idx < 0:
                # 목록에서 빠진(보류 중인) 항목은 디코더를 다시 열 수 없다 — 끊지 않고 그대로 둔다
                return False, "목록에서 삭제된 항목은 이동할 수 없습니다. 다음 전환(TAKE·다음)을 눌러 주세요."
            self.position = frame
            if self.mode == "end-hold":
                self.mode = "play"
            elif self.mode == "stop":
                self.mode = "standby"
            self._state_seq += 1
            name = item["name"]
        self._stop_decoders(keep_pvw=True)
        self._open_decoder(idx, frame, self.active)
        self.start_clock()
        self._cue_pvw_async()
        return True, (f"{name} {S.fmt_seconds(target)}로 이동했습니다 "
                      f"({delta:+.0f}초).")

    # --- 시계 -------------------------------------------------------------
    def start_clock(self):
        with self.lock:
            if self._clock_run:
                return
            self._clock_run = True
            self._clock_gen += 1
            gen = self._clock_gen
            self._tick_n = 0
            self._start_time = S.time.monotonic()
        self._clock_thread = S.threading.Thread(target=self._clock_loop,
                                              args=(gen,), daemon=True)
        self._clock_thread.start()

    def stop_clock(self):
        with self.lock:
            self._clock_run = False
            self._clock_gen += 1

    @property
    def clock_running(self):
        with self.lock:
            return self._clock_run

    def _clock_loop(self, gen=None):
        while True:
            with self.lock:
                if not self._clock_run or (gen is not None
                                           and gen != self._clock_gen):
                    return
                self._tick_n += 1
                n = self._tick_n
                std = self.std
            try:
                self._tick(n)
            except Exception as e:
                self._set_alert(f"재생 처리 오류: {e}")
            target = self._start_time + n * std["den"] / std["num"]
            delay = target - S.time.monotonic()
            if delay > 0:
                S.time.sleep(min(delay, 0.1))
            else:
                with self.lock:
                    self.dropped += 1
                    # 디코더를 여는 등으로 시계가 오래 밀렸으면(느린 PC) 밀린
                    # 프레임을 몰아서 따라잡지 말고 지금 시각을 기준으로 다시
                    # 잡는다. 몰아서 뛰면 클립이 순식간에 끝나 다음 항목으로
                    # 넘어가 버린다.
                    if delay < -0.25:
                        self._start_time = (S.time.monotonic()
                                            - n * std["den"] / std["num"])

    # --- 한 프레임 만들기 --------------------------------------------------
    def _tick(self, n):
        t_tick0 = S.time.monotonic()
        with self.lock:
            std = self.std
            mode = self.mode
            item = self.current_item()
            active = self.active
            start_idx = self.current
            version = self._state_seq
            # TAKE가 꺼내 둔 첫 프레임·첫 소리 (있으면 이번 틱에 그대로 내보낸다)
            take_pack = self._take_pack
            self._take_pack = None
        samples = S.program_samples(std, n)
        frame = None
        audio = None
        advance = False
        stale = False
        if mode == "play" and item and take_pack is not None:
            # TAKE 직후 첫 프레임: 디코더에서 또 꺼내면 첫 소리(약 33ms)가 빠지고
            # 첫 화면도 건너뛴다. PVW에서 꺼낸 그 프레임을 그대로 송출한다.
            frame, audio = take_pack
            if audio is None:
                audio = S.silence(samples)
            if self._take_fade:
                audio = S.crossfade_audio(self._last_audio, audio)
                self._take_fade = False
            with self.lock:
                if mode == self.mode and self.current == start_idx:
                    self.hold = frame
            self._maybe_preload()
        elif mode == "play" and item:
            dec = self.decoders.get(active)
            # 디코더는 상태를 바꾸는 쪽(재생·이동·TAKE)이 연다. 시계 스레드가
            # 여기서 직접 열면 느린 PC에서 오래 막혀 시계가 밀리고, 동시에
            # 열린 디코더가 서로 덮어써 샌다. 아직 없으면 지난 화면을 유지한다.
            if dec is not None:
                frame = dec.take_frame(0.02)
                # 그사이 다음/이전/탐색으로 상태가 바뀌었으면 옛 클립 프레임을
                # 새 클립에 섞지 않는다 (다음 틱부터 새 상태로 그린다).
                with self.lock:
                    if (self._state_seq != version or self.current != start_idx
                            or self.mode != "play" or self.active != active):
                        stale = True
                if not stale:
                    if frame is None:
                        if dec.eof:
                            advance = True
                        else:
                            # 첫 프레임이 아직 안 온 구간(디코더 시작 직후)에는
                            # 소리도 꺼내지 않는다. 소리만 먼저 꺼내면 늦은
                            # 틱 수만큼 소리가 화면보다 앞서 영구히 어긋난다
                            # (실측 -33ms, 디코더가 느리면 그 이상). 첫 프레임이
                            # 나온 뒤에는 늦은 틱에도 소리를 그대로 흘려보낸다.
                            # 화면이 멈춘 틱에는 소리도 꺼내지 않는다(무음).
                            # 소리만 흘리면 늦은 프레임마다 33ms씩 영구히 앞선다.
                            frame = self._hold_or_black()
                    else:
                        audio = dec.take_audio(samples)
                        # 첫 프레임이 나온 틱부터 소리와 짝을 맞춰 꺼낸다
                        dec.pgm_started = True
                        if self._take_fade:
                            # 방금 TAKE한 항목의 첫 소리: 이전 소리와 20ms 크로스페이드
                            audio = S.crossfade_audio(self._last_audio, audio)
                            self._take_fade = False
                        with self.lock:
                            self.position += 1
                            self.hold = frame
                        self._maybe_preload()
            else:
                frame = self._hold_or_black()
            if not stale and not advance and frame is not None:
                with self.lock:
                    done = self.position >= self.item_frames(item)
                if done:
                    advance = True
        elif mode == "standby":
            frame = self._hold_or_black()
        elif mode == "pause" or mode == "end-hold":
            frame = self._hold_or_black()
        if mode == "play":
            # 클립을 다 읽은 뒤 상태가 바뀌었으면(다음/이전/이동/TAKE) 옛 항목의
            # 끝냄으로 새 항목을 자동으로 넘기지 않는다.
            with self.lock:
                still_same = (not stale and self._state_seq == version
                              and self.current == start_idx
                              and self.mode == "play" and self.active == active)
            if not still_same:
                stale = True
                advance = False
        # stop 일 때도 SDI 신호는 끊기지 않게 블랙 프레임을 계속 보낸다
        if frame is None and not advance and not stale:
            frame = self._black(std)
        if audio is None:
            audio = S.silence(samples)
        if not stale:
            if advance:
                with self.lock:
                    cur_item = self.current_item()
                    hold_end = bool(cur_item and (self._end_action(cur_item) == "hold"
                                                  or cur_item.get("loop")))
                # 뉴스 모드: 항목이 끝나면 끝 화면을 잡고 PVW 다음 항목을 기다린다.
                # 진행은 사람이 TAKE(또는 ▶ 재생·다음)로 한다.
                if hold_end:
                    with self.lock:
                        last = self.hold
                    if last is not None:
                        frame = last
                    audio = S.silence(samples)
                else:
                    audio = S.silence(samples)
            if frame is None:
                frame = self._hold_or_black()
            if audio is None:
                audio = S.silence(samples)
            self.bus.publish(frame, audio)
            with self.lock:
                self.frames_out += 1
                _ms = (S.time.monotonic() - t_tick0) * 1000.0
                _pl = self._proc_lat
                _n = _pl["samples"] + 1
                _pl["samples"] = _n
                _a = 0.1 if _n > 10 else 1.0 / _n
                _pl["last_ms"] = round(_ms, 2)
                _pl["avg_ms"] = round(_pl["avg_ms"] + (_ms - _pl["avg_ms"]) * _a, 2)
                if _ms > _pl["max_ms"]:
                    _pl["max_ms"] = round(_ms, 2)
                self._last_audio = audio[:4096]
                try:
                    self.pgm_peak = S.audio_peak(audio)
                    self.pgm_peak_db = S.audio_peak_dbfs(audio)
                    # 화면이 0.1초마다 읽어도 프레임 사이 피크를 놓치지 않게
                    # peak-hold로 잡고 프레임마다 1dB씩만 내린다.
                    self.pgm_peak_hold_db = [
                        max(new, old - 1.0)
                        for new, old in zip(self.pgm_peak_db,
                                            self.pgm_peak_hold_db)]
                    # REC 입력 미터: 하이퍼덱 항목 재생 중에는 PGM 소리가
                    # 곧 입력 소리다. 그 외에는 입력이 PGM에 없으므로 -60.
                    self.rec_peak_db = (list(self.pgm_peak_db)
                                        if S.is_live_item(item)
                                        else [-60.0, -60.0])
                except Exception:
                    pass
        # PVW: 매 틱 한 프레임 (준비 중/대기 없을 때도 신호와 화면을 유지)
        pframe, paudio = self._pvw_pack(std, samples)
        self.pvw_bus.publish(pframe, paudio)
        if advance:
            self._advance()

    def _hold_or_black(self):
        with self.lock:
            if self.hold:
                return self.hold
            std = self.std
        S.PROGRAM_BLACK.setdefault(id(std), S._black_frame(std))
        return S.PROGRAM_BLACK[id(std)]

    # --- 디코더 -----------------------------------------------------------
    def _build_decoder(self, index, position, slot, item=None, std=None):
        """ffprobe + RawDecoder 생성. start()는 부르는 쪽(또는 작업 스레드)에서 한다."""
        if item is None:
            if not (0 <= index < len(self.items)):
                return None, None
            item = dict(self.items[index])
        std = std or self.std
        if S.is_live_item(item):
            dev = S.role_device(S.load_settings(), "rec_in") or "__test__"
            args = ["-fflags", "nobuffer", "-flags", "low_delay",
                    "-probesize", "1000000", "-analyzeduration", "1000000",
                    *S.decklink_input_args(dev)]
            if dev == "__test__":
                args = ["-re", "-f", "lavfi",
                        "-i", "testsrc2=size=1280x720:rate=30000/1001"]
            dec = S.RawDecoder(f"{slot}:hd1", args, std, has_audio=(dev != "__test__"),
                             info={"fps": "30000/1001", "audio": dev != "__test__"},
                             buffer_max=3)
            dec.deinterlace = False
            return item, dec
        start, end = self._trim(item)
        offset = start + position * std["den"] / std["num"]
        if end is not None and offset >= end:
            offset = max(start, end - 0.1)
        info = S.probe(item.get("path", "")) or {}
        # 구간 끝(end)은 디코더에 넘기지 않는다. 넘기면 길이 +1초 때
        # 디코더를 다시 열어야 해 화면이 끊긴다. 끝 종료는 시계가
        # position >= item_frames에서 처리한다 (길이는 시간만 바꾼다).
        dec = S.RawDecoder(f"{slot}:{index}", S.clip_decoder_args(item["path"],
                                                             offset, None),
                         std, has_audio=bool(info.get("audio")),
                         info=info)
        dec.deinterlace = S.should_deinterlace_source(std, info)
        return item, dec

    def _open_decoder(self, index, position, slot, prewarm=False):
        """클립 하나를 디코딩하는 ffmpeg를 (슬롯 A/B에) 띄운다."""
        if not (0 <= index < len(self.items)):
            return None
        item, dec = self._build_decoder(index, position, slot)
        if dec is None:
            return None
        with self.lock:
            old = self.decoders.get(slot)
        if old is not None:
            self._stop_async(old)
        ok, err = dec.start()
        if not ok:
            self._set_alert(f"{item.get('name', '')} 디코더 실패: {err}")
            with self.lock:
                if self.decoders.get(slot) is old or self.decoders.get(slot) is None:
                    self.decoders[slot] = None
                    self._state_seq += 1
            return None
        with self.lock:
            prev = self.decoders.get(slot)
            self.decoders[slot] = dec
            if not prewarm:
                self.active = slot
                self._state_seq += 1
        # 그사이 다른 곳이 넣은 디코더가 있으면 멈춰 샌 프로세스가 없게 한다
        if prev is not None and prev is not dec and prev is not old:
            self._stop_async(prev)
        return dec

    def _maybe_preload(self):
        """지금 클립이 끝나기 2초 전에 다음 클립 디코더를 반대 슬롯에 준비한다.

        ffprobe와 ffmpeg 시작은 80~100ms 걸려 프레임 시계를 멈추게 하므로
        시계 스레드에서는 작업 스레드만 띄우고 바로 돌아온다.
        """
        with self.lock:
            item = self.current_item()
            if not item or self.mode != "play":
                return
            # PVW가 다음 항목을 이미 맡고 있으면 그 디코더를 그대로 쓴다
            if self.pvw_ready or self.pvw_pending:
                return
            remain = self.item_frames(item) - self.position
            if remain > 60:
                return
            nxt = self.next_playable(self.current)
            if nxt is None or self.preload_idx == nxt:
                return
            other = "B" if self.active == "A" else "A"
            if self.decoders.get(other) is not None:
                return
            self._preload_token += 1
            token = self._preload_token
            epoch = self._epoch
            self.preload_idx = nxt
            std = self.std
            thread = S.threading.Thread(target=self._preload_worker,
                                      args=(nxt, other, token, dict(item), std, epoch),
                                      daemon=True, name="program-preload")
            self._preload_thread = thread
        thread.start()

    def _preload_worker(self, index, slot, token, _current_item, std, epoch=None):
        """다음 클립의 ffprobe·디코더 시작을 프레임 시계 밖에서 처리한다."""
        with self.lock:
            if token != self._preload_token or self.preload_idx != index \
                    or not (0 <= index < len(self.items)):
                return
            item = dict(self.items[index])
        try:
            _item, dec = self._build_decoder(index, 0, slot, item=item, std=std)
            if dec is None:
                return
            ok, err = dec.start()
        except Exception as e:
            ok, dec, err = False, None, str(e)
        if not ok:
            with self.lock:
                current = (token == self._preload_token and self.preload_idx == index
                           and (epoch is None or epoch == self._epoch))
                if current:
                    self.preload_idx = -1
            if current:
                self._set_alert(f"{item.get('name', '')} 미리 준비 실패: {err}")
            return
        with self.lock:
            stale = (token != self._preload_token or self.preload_idx != index
                     or self.decoders.get(slot) is not None
                     or (epoch is not None and epoch != self._epoch))
            if not stale:
                self.decoders[slot] = dec
        if stale:
            dec.stop()

    def _stop_decoders(self, keep_pvw=False, keep_preload=False, background=False):
        """디코더를 모두 멈춘다. keep_pvw=True면 PVW 대기 항목은 살려 둔다
        (멈춤 항목의 끝 화면을 잡고 있을 때 다음 항목 대기를 유지).

        keep_preload=True면 미리 받아 둔 다음 클립(반대 슬롯)은 살려 둔다
        (이동했다고 다음 클립을 다시 열면 전환 때 검은 화면이 생긴다).
        background=True면 프로세스를 끄는 일은 작업 스레드에 맡기고 바로 돌아온다
        (모드 전환 응답이 ffmpeg 정지를 기다리지 않게).
        """
        with self.lock:
            pvw_slot = self.other_slot()
            other = self.decoders.get(pvw_slot)
            keep_slot = False
            if other is not None:
                if keep_pvw and self.pvw_ready:
                    keep_slot = True
                elif keep_preload and self.preload_idx >= 0:
                    keep_slot = True
            if not keep_slot:
                keep_preload = False
            self._state_seq += 1
            decs = []
            for slot, dec in list(self.decoders.items()):
                if keep_slot and slot == pvw_slot:
                    continue
                decs.append((slot, dec))
                self.decoders[slot] = None
            if not keep_preload:
                self._preload_token += 1
                self.preload_idx = -1
            if not keep_pvw:
                self._clear_pvw_locked()
        if background:
            if decs:
                S.threading.Thread(target=self._stop_decs, args=(decs,),
                                 daemon=True, name="dec-stop").start()
            return
        self._stop_decs(decs)

    @staticmethod
    def _stop_decs(decs):
        for _slot, dec in decs:
            if dec is not None:
                try:
                    dec.stop()
                except Exception:
                    pass

    @staticmethod
    def _stop_async(dec):
        """디코더 프로세스 끄기를 작업 스레드로 미룬다 (응답·시계를 막지 않는다)."""
        if dec is None:
            return
        S.threading.Thread(target=S.ProgramPlayer._stop_decs,
                         args=([(None, dec)],), daemon=True,
                         name="dec-stop").start()

    # --- 조작 -------------------------------------------------------------
    def load(self, items, current=None):
        """플레이리스트를 서버에 올린다 (경로·구간·멈춤·제외).

        v2.4.3 단일 엔진: 재생 엔진의 현재 항목(self.current)이 권위다.
        - 조작기가 보낸 current 힌트는 서버가 현재 항목을 잃었을 때만 쓴다.
        - 목록이 바뀌어 자리 번호가 밀리면 같은 파일의 새 자리로 따라간다.
        - 현재 항목이 목록에서 빠지면 다음 전환(TAKE·다음·정지)까지 보류(_held_item)로
          유지한다 — 목록 sync 로 재생·송출이 끊기지 않게.
        - 빈 목록은 지금 목록을 지우지 않는다 (다른 창·새로 연 화면의 빈 sync).

        ⚠︎ 켜져 있는 송출을 목록 sync 가 지우면 안 된다:
        - 빈 목록(다른 창·새로 연 화면이 아직 목록을 못 읽은 상태)은 무시한다.
        - 서버가 비어 있으면 조작기가 알려 준 자리를 받아들인다.
        """
        clean = []
        for it in items or []:
            path = str(it.get("path") or "")
            source = str(it.get("source") or "")
            # v2.3.9: E-VCR 빈 슬롯은 경로가 없어도 자리를 지킨다 (앞뒤 항목 번호 유지)
            empty_slot = bool(it.get("empty")) and not path \
                and source not in S.LIVE_SOURCES
            if not path and source not in S.LIVE_SOURCES and not empty_slot:
                continue
            entry = {"id": str(it.get("id") or path or source),
                     "title": it.get("title") or it.get("name") or S.Path(path).name,
                     "target": (str(it.get("clip") or it.get("name") or "")
                                if source in S.LIVE_SOURCES else path),
                     "path": path,
                     "name": it.get("name") or S.Path(path).name, "source": source,
                     "clip": str(it.get("clip") or it.get("name") or ""),
                     "duration": float(it.get("duration") or 0),
                     "trimStart": float(it.get("trimStart") or 0),
                     "trimEnd": it.get("trimEnd"),
                     "stopAfter": bool(it.get("stopAfter"))
                     or str(it.get("endAction") or "").lower() == "hold",
                     "endAction": ("next" if str(it.get("endAction") or "").lower() == "next"
                                   and not it.get("stopAfter") else "hold"),
                     "loop": bool(it.get("loop")),
                     "excluded": bool(it.get("excluded")),
                     "empty": empty_slot,
                     "slot_status": str(it.get("slot_status")
                                        or ("empty" if empty_slot else ""))}
            if entry["trimEnd"] in ("", None):
                entry["trimEnd"] = None
            elif entry["trimEnd"] is not None:
                entry["trimEnd"] = float(entry["trimEnd"])
            if not entry["duration"] and path:
                info = S.probe(path) or {}
                entry["duration"] = float(info.get("duration") or 0)
            clean.append(entry)
        with self.lock:
            # 빈 목록은 지금 목록을 지우지 않는다 (다른 창의 빈 sync·새로 연 화면)
            if not clean and self.items:
                S.log_event("program", "빈 목록 sync 무시 (지금 목록 유지)")
                return len(self.items)
            keep = self.current
            old_item = (self.items[keep] if 0 <= keep < len(self.items)
                        else None)
            if old_item is None and self._held_item is not None:
                old_item = self._held_item
            old_path = old_item["path"] if old_item else None
            try:
                nc = int(current) if current is not None else -1
            except (TypeError, ValueError):
                nc = -1
            # 새 목록에서 지금 항목 찾기 (같은 파일 = 같은 경로 / 이름 같은 빈 슬롯)
            found = -1
            if old_item is not None:
                if old_path:
                    for i, c in enumerate(clean):
                        if c["path"] == old_path:
                            found = i
                            break
                else:
                    for i, c in enumerate(clean):
                        if (not c["path"] and c.get("empty")
                                and old_item.get("empty")
                                and c.get("name") == old_item.get("name")):
                            found = i
                            break
            self.items = clean
            held_now = False
            changed = False
            if old_item is not None:
                if found >= 0:
                    # 앞쪽에 파일을 끼워 넣어 자리 번호가 밀렸으면 같은 파일 자리로 따라간다
                    self.current = keep = found
                    self._held_item = None
                else:
                    # v2.4.2: PGM 에 올라간 항목이 목록에서 빠졌다 → 다음 전환(TAKE·다음·정지)까지
                    # 지금 클립을 그대로 유지한다 (목록에서 지웠다고 송출이 검게 끊기지 않게).
                    self.current = -1
                    self._held_item = dict(old_item)
                    held_now = True
                    S.log_event("program", "목록과 달라진 항목은 다음 전환까지 유지: "
                                         + str(old_item.get("name", "")))
            else:
                self._held_item = None
                # 서버에 현재 항목이 없을 때만 조작기가 알려 준 자리를 채택한다
                # (재생을 시작하지는 않는다: 스탠바이 상태로 둔다)
                if 0 <= nc < len(clean):
                    self.current = keep = nc
                    self.position = 0
                    if self.mode == "stop":
                        self.mode = "standby"
                    changed = True
                elif self.mode != "stop" or keep >= 0:
                    self.current = -1
                    self.position = 0
                    self.mode = "stop"
                    changed = True
            if changed or held_now:
                self._state_seq += 1
            # PVW 항목도 같은 파일의 새 자리로 따라간다.
            # 목록에서 사라졌거나 PGM 과 같은 항목이 됐을 때만 비우고 곧바로 다시 세운다.
            stale_pvw = False
            if self.pvw_index >= 0:
                if self.pvw_index >= len(self.items):
                    stale_pvw = True
                elif not self.pvw_path:
                    # 경로를 모르는 예약은 그대로 둔다
                    pass
                else:
                    if self.items[self.pvw_index]["path"] == self.pvw_path:
                        pvw_new = self.pvw_index
                    else:
                        pvw_new = -1
                        for i, c in enumerate(self.items):
                            if c["path"] == self.pvw_path:
                                pvw_new = i
                                break
                    if pvw_new < 0 or (pvw_new == self.current and self.mode != "stop"):
                        stale_pvw = True
                    else:
                        self.pvw_index = pvw_new
            if stale_pvw:
                self._clear_pvw_locked()
        if changed:
            self._stop_decoders()
        # v2.4.3: 항목이 있는 동안 서버 시계는 항상 돈다 (단일 엔진)
        if clean:
            self.start_clock()
        self._cue_pvw_async(force=stale_pvw)
        return len(clean)

    def play(self):
        # 수동 넘김 대기 중 첫 재생 입력(스페이스바/▶)은 재생이 아니라
        # 다음 아이템 스탠바이까지만 한다. 한 번 더 눌러야 재생된다.
        with self.lock:
            waiting = (self.mode == "end-hold"
                       and self._playable(self.hold_pending))
        if waiting:
            return self.manual_advance()
        gen = self._next_cmd_epoch()
        with self.lock:
            self.hold_pending = -1
            if self.mode == "play":
                return True, "이미 재생 중입니다."
            if self.mode == "end-hold":
                # 멈춤 항목이 마지막 화면에서 멈춰 있으면 다음 항목부터 시작한다
                # (다음이 없으면 목록 처음(전체 반복 때) 또는 지금 항목을 처음부터).
                idx = self.next_playable(self.current)
                if idx is None and self.loop == "all":
                    idx = self.first_playable()
                if idx is None:
                    idx = self.current if self._playable(self.current) \
                        else self.first_playable()
                if idx is None:
                    return False, "재생할 항목이 없습니다. 재생에서 제외를 해제해 주세요."
                self.current = idx
                self._held_item = None
                self.position = 0
                self.mode = "play"
                self._state_seq += 1
                item = self.items[idx]
                resume_at, same = 0, False
            else:
                idx = self.current
                same = 0 <= idx and self._playable(idx)
                if not same:
                    idx = self.next_playable(self.current if self.current >= 0 else -1)
                    if idx is None:
                        idx = self.first_playable()
                if idx is None:
                    return False, "재생할 항목이 없습니다. 재생에서 제외를 해제해 주세요."
                resume_at = self.position if same else 0
                self.current = idx
                self._held_item = None
                self.position = resume_at
                self.mode = "play"
                self._state_seq += 1
                item = self.items[idx]
            dec = self.decoders.get(self.active)
            slot_now = self.active
            idx_name = item.get("name", "")
        opened = None
        # 디코더를 열기 전에 이미 다른 조작이 먼저 처리됐으면 열지 않는다
        with self.lock:
            if gen != self._cmd_token:
                return False, "다른 조작이 먼저 처리되어 재생을 시작하지 않았습니다."
        if dec is None or not same:
            opened = self._open_decoder(idx, resume_at, slot_now)
            if opened is None:
                # 디코더를 열지 못했다(ffmpeg 없음·파일 못 읽음 등): 재생 상태를
                # 되돌리고 이유를 화면에 보여 준다 (버튼만 반응 없는 일이 없게).
                with self.lock:
                    if self.current == idx and self.mode == "play":
                        self.mode = "stop"
                        self.position = 0
                        self._state_seq += 1
                    reason = str((self.alert or {}).get("text") or "")
                status = S.ffmpeg_status()
                hint = " " + status["message"] if not status["ok"] else ""
                return False, ("재생할 수 없습니다: " + idx_name
                               + (" — " + reason if reason else "") + hint)
        # 같은 디코더를 이어 쓸 때(일시정지·스탠바이·Hold 후 재생)는
        # 버퍼를 비우지 않는다. 비디오 파이프가 막혀 있는 동안 ffmpeg는
        # 소리를 영상보다 약 0.45초 먼저 채워 두는데, 영상은 2프레임
        # 정도만 비우고 소리를 전부 비우면 소리가 화면보다 그만큼
        # 빨라진다 (실측 -0.47초). flush는 클립이 바뀔 때만 쓴다.
        with self.lock:
            superseded = (gen != self._cmd_token)
            if superseded and opened is not None and self.decoders.get(slot_now) is opened:
                self.decoders[slot_now] = None
            elif not superseded:
                self._flush_transition_locked()
        if superseded:
            # 여는 사이 정지·다른 조작이 먼저 처리됐다 → 이 재생을 시작하지 않는다
            if opened is not None:
                self._stop_async(opened)
            return False, "다른 조작이 먼저 처리되어 재생을 시작하지 않았습니다."
        self.start_clock()
        self._cue_pvw_async()
        return True, f"재생: {item['name']}"

    def pause(self):
        self._next_cmd_epoch()
        with self.lock:
            if self.mode != "play":
                return False, "재생 중이 아닙니다."
            self.mode = "pause"
            self._state_seq += 1
            item = self.current_item()
        # v2.4.3: pause 는 PVW 준비 세대를 건드리지 않는다 (준비 중인 다음 항목 유지)
        self._cue_pvw_async()
        return True, f"일시정지: {(item or {}).get('name', '')} (소리는 무음)"

    def stop(self):
        self._next_cmd_epoch()
        with self.lock:
            self.hold_pending = -1
            self.mode = "stop"
            self.position = 0
            self._held_item = None
            self._state_seq += 1
            self.hold = None
            self._take_pack = None
        # PVW 대기 항목은 살려 둔다: PGM을 멈춰도 4번 출력의 스탠바이 화면은 유지
        # (디코더 프로세스를 끄는 일은 뒤로 미룬다 → 모드 전환 응답이 바로 돌아온다)
        self._stop_decoders(keep_pvw=True, background=True)
        # 준비 중이던 PVW 작업은 버리고(세대·토큰 올림) 처음부터 다시 세운다
        with self.lock:
            if self.pvw_pending:
                self._clear_pvw_locked()
        self.bus.publish(S.PROGRAM_BLACK.setdefault(id(self.std), S._black_frame(self.std)),
                         S.silence(S.program_samples(self.std, max(1, self._tick_n))))
        # v2.4.3: 정지 상태에서도 PVW 는 다음 항목을 세운다 (덱링크 출력 ON/OFF 무관).
        # 고아가 된 pvw_index 도 여기서 새 예약으로 정리된다.
        self._cue_pvw_async(force=True)
        return True, "정지했습니다 (PGM 블랙 + 무음 · PVW 스탠바이 유지)."

    def standby(self, index=None):
        gen = self._next_cmd_epoch()
        with self.lock:
            idx = self.current if index is None else int(index)
            if not self._playable(idx):
                idx = self.next_playable(self.current)
            if idx is None:
                return False, "스탠바이할 클립이 없습니다."
            self.current = idx
            self._held_item = None
            self.position = 0
            self.mode = "standby"
            self.hold_pending = -1
            self._state_seq += 1
            self.hold = None
            item = self.items[idx]
            slot_now = self.active
        # v2.3.4: 스탠바이는 PGM 엔진만 바꾼다. PVW 대기 디코더는 살려 둔다.
        self._stop_decoders(keep_pvw=True)
        dec = self._open_decoder(idx, 0, slot_now)
        first = dec.take_frame(1.5) if dec else None
        with self.lock:
            superseded = (gen != self._cmd_token)
            if superseded and dec is not None and self.decoders.get(slot_now) is dec:
                self.decoders[slot_now] = None
            elif not superseded and first is not None:
                self.hold = first
        if superseded:
            if dec is not None:
                self._stop_async(dec)
            return False, "다른 조작이 먼저 처리되어 스탠바이를 취소했습니다."
        if dec is not None and first is not None:
            # 꺼낸 첫 프레임 1장 몫의 소리만 버린다 (나머지는 영상과 짝이 맞는다)
            dec.take_audio(S.program_samples(self.std, 1), timeout=0)
        self.start_clock()
        self._cue_pvw_async()
        return True, f"재생 준비중: {item['name']} 첫 화면에서 대기합니다."

    def next(self):
        # 수동 넘김 ON + Hold면 다음 아이템 스탠바이까지만 (재생은 스페이스바)
        manual = self._manual_next_standby()
        if manual is not None:
            return manual
        with self.lock:
            cur = self.current
        nxt = self.next_playable(cur)
        if nxt is None:
            first = self.first_playable()
            if self.loop == "all" and first is not None:
                nxt = first
        if nxt is None:
            return False, "다음 파일이 없습니다."
        return self._goto(nxt, play=True)

    def prev(self):
        with self.lock:
            cur = self.current
        nxt = self.prev_playable(cur)
        if nxt is None:
            return False, "이전 파일이 없습니다."
        return self._goto(nxt, play=True)

    def _goto(self, index, play=True):
        self._next_cmd_epoch()
        with self.lock:
            nxt = self.next_playable(index)
            pre = bool(play and self.preload_idx == index
                       and self.decoders.get(self.other_slot()) is not None)
            keep_pvw = bool(self.pvw_ready and self.pvw_index != index)
            keep_pre = bool(not keep_pvw and self.preload_idx >= 0
                            and self.preload_idx == nxt and nxt != index)
            self.current = index
            self._held_item = None
            self.position = 0
            self.mode = "play" if play else "standby"
            self._state_seq += 1
            item = self.items[index]
        if pre:
            # 다음 클립으로 미리 받아 둔 디코더가 있으면 그대로 갈아 끼운다 (검은 화면 없음)
            self._swap_to(index, 0, "play")
        else:
            # 준비된 다음 클립(PVW·프리로드)은 버리지 않는다
            self._stop_decoders(keep_pvw=keep_pvw, keep_preload=keep_pre)
            self._open_decoder(index, 0, self.active)
        self.start_clock()
        self._cue_pvw_async()
        return True, f"{index + 1}번 {item['name']}"

    def goto(self, index, seconds=0.0, play=True):
        """지정한 항목의 지정 지점으로 바로 간다 (브라우저 조작을 그대로 반영).

        v2.0.4: 예전에는 무엇을 하든 _stop_decoders()로 두 엔진을 모두 버렸다.
        그래서 더블클릭으로 이동할 때마다 준비해 둔 다음 클립(PVW)까지 사라져
        0.2~0.5초 검은 화면 뒤에 다시 준비해야 했다. 이제는
          - 가는 항목이 PVW에 준비돼 있으면 그 디코더를 그대로 PGM으로 올리고(TAKE와 같은
            방식), - 아니면 PVW·프리로드는 살려 둔 채 지금 엔진만 바꾼다.
        """
        gen = self._next_cmd_epoch()
        with self.lock:
            if not (0 <= index < len(self.items)):
                return False, "항목을 찾을 수 없습니다."
            std = self.std
            item = self.items[index]
            frame = int(round(float(seconds or 0) * std["num"] / std["den"]))
            frame = max(0, min(frame, self.item_frames(item) - 1))
            # 시작 지점(0초)으로 가는 것이고 그 항목이 PVW에 준비돼 있으면
            # 디코더를 새로 열지 않고 PVW 엔진을 그대로 PGM으로 쓴다
            promote = bool(play and frame == 0 and self.pvw_ready
                           and self.pvw_index == index)
            nxt = self.next_playable(index)
            keep_pre = bool(not promote and self.preload_idx >= 0
                            and self.preload_idx == nxt and nxt != index)
            keep_pvw = bool(not promote and self.pvw_ready
                            and self.pvw_index != index)
            self.current = index
            self._held_item = None
            self.position = frame
            self.mode = "play" if play else "standby"
            self._state_seq += 1
            name = item["name"]
            slot_now = self.active
        if promote:
            pack = self._switch_to_pvw()
            if pack is not None:
                with self.lock:
                    self._take_pack = pack      # 다음 틱이 이 프레임을 그대로 내보낸다
                self.start_clock()
                self._cue_pvw_async()
                return True, f"{index + 1}번 {name} (PVW에서 바로 올렸습니다)"
        self._stop_decoders(keep_pvw=keep_pvw, keep_preload=keep_pre)
        opened = self._open_decoder(index, frame, slot_now)
        with self.lock:
            superseded = (gen != self._cmd_token)
            if superseded and opened is not None and self.decoders.get(slot_now) is opened:
                self.decoders[slot_now] = None
        if superseded:
            if opened is not None:
                self._stop_async(opened)
            return False, "다른 조작이 먼저 처리되어 이동을 취소했습니다."
        self.start_clock()
        self._cue_pvw_async()
        return True, f"{index + 1}번 {name}" + ("" if play else " 준비")

    def seek(self, seconds):
        self._next_cmd_epoch()
        with self.lock:
            item = self.current_item()
            if item is None:
                return False, "재생 중인 파일이 없습니다."
            std = self.std
            start, end = self._trim(item)
            total = self.item_frames(item)
            frame = int(round(float(seconds) * std["num"] / std["den"]))
            frame = max(0, min(frame, total - 1))
            self.position = frame
            keep_mode = self.mode
            if keep_mode == "stop":
                keep_mode = "standby"
            self.mode = keep_mode
            self._state_seq += 1
            idx = self.current
            if idx < 0:
                return False, "목록에서 삭제된 항목은 이동할 수 없습니다. 다음 전환(TAKE·다음)을 눌러 주세요."
            nxt = self.next_playable(idx)
            keep_pre = bool(not self.pvw_ready and self.preload_idx >= 0
                            and self.preload_idx == nxt)
        # 탐색은 지금 클립만 다시 연다: PVW 대기·미리 받아 둔 다음 클립은 그대로 둔다
        self._stop_decoders(keep_pvw=True, keep_preload=keep_pre)
        self._open_decoder(idx, frame, self.active)
        self.start_clock()
        self._cue_pvw_async()
        return True, f"{S.fmt_seconds(frame * self.std['den'] / self.std['num'])}로 이동"

    def trim(self, index, trim_start=None, trim_end=None):
        """구간 시작/끝을 바꾸다. 끝만 바뀌면 재생을 끊지 않고 그대로 이어진다."""
        with self.lock:
            if not (0 <= index < len(self.items)):
                return False, "항목을 찾을 수 없습니다."
            item = self.items[index]
            old_start, old_end = self._trim(item)
            if trim_start is not None:
                item["trimStart"] = float(trim_start)
            if trim_end is not None:
                item["trimEnd"] = None if trim_end == "" else float(trim_end)
            new_start, new_end = self._trim(item)
            name = item["name"]
            if index == self.current:
                start_changed = abs(new_start - old_start) > 0.01
                if start_changed:
                    self.position = 0
                total = self.item_frames(item)
                if self.position >= total:
                    self.position = max(0, total - 1)
                self._state_seq += 1
                # 끝만 바뀌면 디코더를 다시 열지 않는다 (길이는 시간만 바꾼다)
        self._cue_pvw_async()
        return True, f"{name} 구간을 바꿨습니다."

    def set_loop(self, mode):
        if mode not in ("off", "all", "one"):
            return False, "루프 모드는 off/all/one 중 하나입니다."
        with self.lock:
            self.loop = mode
        self._cue_pvw_async()
        return True, {"off": "루프를 껐습니다.",
                      "all": "전체 반복으로 바꿨습니다.",
                      "one": "한 파일 반복으로 바꿨습니다."}[mode]

    def _manual_hold_enabled(self):
        """수동 넘김 켜짐 여부. 처음 읽을 때 설정 파일 값을 가져온다."""
        if self.manual_hold is None:
            try:
                self.manual_hold = bool(S.load_settings().get("manual_hold_advance"))
            except Exception:
                self.manual_hold = False
        return bool(self.manual_hold)

    def set_manual_hold(self, on):
        """홀드 수동 넘김 토글.

        켜면 Hold 항목이 끝나도 다음 첫 화면이 PGM으로 바로 넘어오지 않고
        끝 화면을 유지한다. [다음 아이템 스탠바이]를 눌러야 넘어온다.
        대기 중에 끄면 그 자리에서 다음 첫 화면을 PGM으로 올린다.
        """
        on = bool(on)
        with self.lock:
            self.manual_hold = on
            pending = self.hold_pending
            waiting = (self.mode == "end-hold" and self._playable(pending))
        try:
            S.save_settings({"manual_hold_advance": on})
        except Exception:
            pass
        if not on and waiting:
            ok, msg = self.manual_advance()
            return ok, "수동 넘김을 껐습니다. " + msg
        return True, ("✋ 수동 넘김 ON: Hold가 끝나면 끝 화면에서 기다립니다. "
                      "[다음 아이템 스탠바이]를 눌러야 다음 첫 화면이 올라옵니다."
                      if on else
                      "수동 넘김 OFF: Hold가 끝나면 다음 첫 화면이 바로 PGM에 올라옵니다.")

    def manual_advance(self):
        """다음 아이템 스탠바이: 첫 화면만 PGM으로 넘기고 재생은 하지 않는다.

        mode가 standby로 남아 첫 화면에서 대기한다. 재생은 운영자가
        스페이스바(▶ 재생)를 눌러야 시작된다 (play()).
        """
        with self.lock:
            pending = self.hold_pending
            waiting = (self.mode == "end-hold" and self._playable(pending))
        if not waiting:
            return False, "수동 넘김 대기 중이 아닙니다. Hold 항목이 끝난 뒤에 눌러 주세요."
        ok, msg = self.standby(pending)
        if ok:
            msg = ("⏸ 다음 아이템 스탠바이: " + msg
                   + " 넘김만 됐습니다. 재생은 스페이스바를 누르세요.")
        return ok, msg

    def _end_action(self, item):
        """항목 끝 동작: hold=다음 클립 첫 화면에서 대기, next=연속 자동 재생.

        항목에 명시(endAction/stopAfter)가 있으면 그걸 따르고,
        없으면 hold(다음 첫 화면 대기)가 기본이다. 연속으로 돌리려면
        항목 토글이나 [전체 연속]으로 바꾼다.
        """
        if item:
            ea = str(item.get("endAction") or "").lower()
            if ea in ("hold", "next"):
                return ea
            if item.get("stopAfter"):
                return "hold"
        return "hold"

    def _hold_mode_locked(self):
        """v2.4.0 2×2 — 전체 홀드(Hold ON) 여부. lock을 잡은 상태에서 부른다.

        재생 가능한 항목이 모두 Hold(endAction != "next")면 True(전체 홀드 ON),
        하나라도 연속(next)이면 False(전체 연속, Hold OFF). 항목이 없으면 Hold.
        static/js/switcher-state.js 의 playModeOf() 와 같은 규칙(단일 원천).
        """
        for i in range(len(self.items)):
            if not self._playable(i):
                continue
            if self._end_action(self.items[i]) == "next":
                return False
        return True

    def hold_mode(self):
        with self.lock:
            return self._hold_mode_locked()

    def _advance(self):
        """클립이 끝났을 때.

        - 반복: 같은 클립 다시 재생
        - Hold: 다음 클립 첫 화면을 PGM에 띄워 놓고 대기한다
          (끝 화면에 머물지 않고, TAKE를 따로 누를 필요도 없다.
           ▶ 재생/스페이스바를 누르면 그 클립이 시작된다)
        - 연속(next): 다음 클립을 바로 이어서 재생한다
        - 다음이 없으면 마지막 화면을 잡고 멈춘다
        """
        with self.lock:
            cur = self.current
            item = self.current_item()
            loop = self.loop
            item_loop = bool(item and item.get("loop"))
            hold = self._hold_mode_locked()   # v2.4.0 2×2: 전체 홀드 ON / 전체 연속
        if (loop == "one" or item_loop) and cur >= 0:
            self._swap_to(cur, 0, "play")
            self._cue_pvw_async()
            return
        nxt = self.next_playable(cur)
        if nxt is None and loop == "all":
            first = self.first_playable()
            if first is not None and first != cur:
                nxt = first
        if nxt is None:
            with self.lock:
                self.mode = "end-hold"
                self._state_seq += 1
            self._stop_decoders(keep_pvw=True)
            self._cue_pvw_async()
            return
        if hold and self._manual_hold_enabled():
            # 수동 넘김: 다음 첫 화면을 바로 올리지 않고 끝 화면을 유지한다.
            # 운영자가 [다음 아이템 스탠바이]를 눌러야 넘어온다 (송출 중
            # 다음 아이템을 늦게 보여 주고 싶을 때).
            with self.lock:
                self.mode = "end-hold"
                self.hold_pending = nxt
                self._state_seq += 1
            self._stop_decoders(keep_pvw=True)
            self._cue_pvw_async()
            return
        if hold:
            # 전체 홀드(Hold ON): PVW에 다음 클립이 준비돼 있으면 그 엔진을 그대로
            # PGM으로 올리되 재생은 시작하지 않고 첫 화면에서 대기(standby)한다.
            with self.lock:
                pvw_ready = bool(self.pvw_ready and self.pvw_index == nxt)
            if pvw_ready:
                pack = self._switch_to_pvw(in_tick=True, outcome="standby")
                if pack is not None:
                    with self.lock:
                        self._state_seq += 1
                    self._cue_pvw_async()
                    return
            # 준비가 안 됐으면 다음 클립을 열어 첫 화면에서 대기시킨다
            self.standby(nxt)
            return
        # 전체 연속(Hold OFF): PVW에 준비된 다음 클립이면 TAKE처럼 바로 이어 재생
        with self.lock:
            pvw_ready = bool(self.pvw_ready and self.pvw_index == nxt)
        if pvw_ready:
            pack = self._switch_to_pvw(in_tick=True)
            if pack is not None:
                with self.lock:
                    self._take_pack = pack
                self._cue_pvw_async()
                return
        self._swap_to(nxt, 0, "play")
        self._cue_pvw_async()

    def _swap_to(self, index, position, mode):
        """미리 받아 둔 다음 클립이 있으면 그 슬롯으로 바꿔 끼운다 (검은 화면 없음)."""
        with self.lock:
            pre = self.preload_idx == index
            other = "B" if self.active == "A" else "A"
        if pre and self.decoders.get(other) is not None:
            old_slot = self.active
            with self.lock:
                self.active = other
                self.current = index
                self._held_item = None
                self.position = 0
                self.mode = mode
                self.preload_idx = -1
                self._preload_token += 1
                self._state_seq += 1
                dec = self.decoders.get(other)
                old = self.decoders.get(old_slot)
                self.decoders[old_slot] = None
            if mode == "standby":
                first = dec.take_frame(1.0)
                if first is not None:
                    with self.lock:
                        self.hold = first
                    # 꺼낸 첫 프레임 1장 몫의 소리만 버린다. 소리를 전부
                    # 비우면 재생 때 소리가 화면보다 약 0.47초 빨라진다.
                    dec.take_audio(S.program_samples(self.std, 1), timeout=0)
            # play 모드에서는 미리 받아 둔 영상·소리 짝을 그대로 쓴다
            if old is not None:
                self._stop_async(old)
            self._cue_pvw_async()
            return
        with self.lock:
            self.current = index
            self._held_item = None
            self.position = position
            self.mode = mode
            self._state_seq += 1
        self._stop_decoders()
        dec = self._open_decoder(index, position, self.active)
        if mode == "standby" and dec is not None:
            first = dec.take_frame(1.0)
            if first is not None:
                with self.lock:
                    self.hold = first
                # 꺼낸 첫 프레임 1장 몫의 소리만 버린다 (standby()와 동일)
                dec.take_audio(S.program_samples(self.std, 1), timeout=0)
        self._cue_pvw_async()

    def note_preview(self, delta):
        with self.lock:
            self._preview_clients += delta


PROGRAM_BLACK = {}


def fmt_seconds(value):
    value = max(0, int(round(float(value or 0))))
    return f"{value // 3600}:{(value % 3600) // 60:02d}:{value % 60:02d}"


def put_paired(frame_q, audio_q, frame, audio, state):
    """영상·소리 큐에 한 쌍으로 넣는다. 밀리면 쌍으로 버린다.

    영상만 버리거나 소리만 버리면 ffmpeg가 받는 영상 시간과 소리 시간이
    어긋나 립싱크가 밀린다. 한쪽 큐가 비어 있어 같이 버릴 게 없으면
    빚(debt)으로 기록해 다음에 오는 반대쪽을 버려 개수를 맞춘다.
    버린 쌍 수를 돌려준다.

    빚 상한 3은 임시 방편이다: 상한을 넘은 만큼은 빚으로 기록되지
    않으므로 영상·소리 개수가 그만큼 영구히 어긋난다 (상한을 넘길
    때마다 pair_overflow 카운터에 따로 집계해 상태로 노출한다.
    동작 자체는 바꾸지 않는다).
    """
    dropped = 0
    # 빚 청산: 지난번에 한쪽만 버렸으면 이번 반대쪽을 버린다
    if state.get("audio_debt", 0) > 0 and not frame_q.full():  # 큐가 가득 찬 동안 상환하면 오디오가 굶어 교착이 유지된다
        state["audio_debt"] -= 1
        audio = None
        dropped += 1
    if state.get("frame_debt", 0) > 0 and not audio_q.full():  # 큐가 가득 찬 동안 상환하면 반대쪽이 굶는다
        state["frame_debt"] -= 1
        frame = None
        dropped += 1
    if frame is not None:
        try:
            frame_q.put_nowait(frame)
        except S.queue.Full:
            try:
                frame_q.get_nowait()
            except Exception:
                pass
            try:
                frame_q.put_nowait(frame)
            except Exception:
                pass
            # 짝인 소리도 하나 버린다
            try:
                audio_q.get_nowait()
            except Exception:
                if state.get("audio_debt", 0) >= 3:
                    # 상한 초과분은 빚으로 못 남겨 개수가 영구히 어긋난다
                    state["pair_overflow"] = state.get("pair_overflow", 0) + 1
                state["audio_debt"] = min(state.get("audio_debt", 0) + 1, 3)  # 빚이 무한히 쌓이면 오디오가 굶어 ffmpeg이 비디오를 읽지 않는 교착이 된다
            dropped += 1
    if audio is not None:
        try:
            audio_q.put_nowait(audio)
        except S.queue.Full:
            try:
                audio_q.get_nowait()
            except Exception:
                pass
            try:
                audio_q.put_nowait(audio)
            except Exception:
                pass
            try:
                frame_q.get_nowait()
            except Exception:
                if state.get("frame_debt", 0) >= 3:
                    state["pair_overflow"] = state.get("pair_overflow", 0) + 1
                state["frame_debt"] = min(state.get("frame_debt", 0) + 1, 3)  # 빚 상한: 반대쪽이 굶어 교착되는 것을 막는다
            dropped += 1
    return dropped
