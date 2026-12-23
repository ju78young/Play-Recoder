"""Media Pipeline — 영상·오디오 파이프라인 + 디코더 어댑터 총괄 (Phase 4).

:class:`~app.playback.playout_engine.PlayoutEngine` 과
:class:`~app.application.BroadcastApplication` 에 연결되는 **미디어 파이프라인
어댑터**다. 명령 흐름은 언제나 단방향이다::

    사용자 명령 → StateManager → (유효성 확인) → PlayoutEngine
        → MediaPipeline(준비/시작/정지/드리프트) → Video/Audio Pipeline
        → (기존 ProgramBus·ProgramOut 등 출력 어댑터) → SDI

- ``begin(item, generation)``: 디코더 준비 + 영상/오디오 출력 소유권 획득.
- ``confirm_output()``: 영상·오디오 소유자 1명, 디코더 생존, ``hardware_required``
  아님을 확인한다. 하나라도 어긋나면 ``(False, reason)`` → ``confirm_output``
  단계에서 ``ON_AIR`` 전이가 차단된다(fail-closed).
- 실제 장비·FFmpeg 가 없는 환경(디코더 팩토리 미연결, ffmpeg 없음)에서는
  ``state="hardware_required"``, ``hardware_required=True`` 로 표시하고 준비를
  거부한다. ``NullDecoderFactory`` 는 소프트웨어 시뮬레이션 전용이며 하드웨어
  검증이 아니다(HARDWARE_REQUIRED).
- 기존 ``server.py`` 의 ``RawDecoder``·``ProgramBus``·``ProgramPlayer`` 는 그대로
  보존한다. 서버에서는 읽기 전용 관찰(``set_legacy_observer``)만 연결한다.
"""
from __future__ import annotations

import threading
import time

from .audio_pipeline import AudioPipeline, LipsyncTracker
from .decoder import DecoderSpec, NullDecoder, open_decoder
from .ffmpeg_backend import (
    DEFAULT_STANDARD,
    PROGRAM_STANDARDS,
    FFmpegBackend,
    clip_decoder_args,
    should_deinterlace_source,
)
from .video_pipeline import VideoPipeline

PHASE4_PHASE = "phase4-media"
HARDWARE_REQUIRED_MESSAGE = (
    "HARDWARE_REQUIRED: 실제 SDI/DeckLink·FFmpeg 출력 프레임·오디오 싱크는 "
    "실장비 검증이 필요합니다 (소프트웨어 파이프라인 시험과 별도)"
)
LIVE_SOURCES = ("hyperdeck1",)


class MediaPipeline:
    """Phase 4 미디어 파이프라인 어댑터 (영상·오디오 준비/상태/드리프트 계측)."""

    name = "MediaPipeline"

    def __init__(self, std=None, *, backend=None, decoder_factory=None,
                 sink=None, clock=time.monotonic, owner="playout",
                 legacy_observer=None, hardware_available=None):
        self.std = dict(std or PROGRAM_STANDARDS[DEFAULT_STANDARD])
        self.backend = backend if backend is not None else FFmpegBackend()
        self.decoder_factory = decoder_factory
        self.clock = clock
        self.owner = str(owner or "playout")
        self._lock = threading.RLock()
        self.video = VideoPipeline(self.std, clock=clock, sink=sink)
        self.audio = AudioPipeline(self.std, clock=clock)
        self._decoder = None
        self._state = "idle"
        self._item = None
        self._item_id = ""
        self._generation = None
        self._error = ""
        self._hardware_required = False
        self._hardware_available = hardware_available
        self._legacy_observer = legacy_observer
        self._frame_index = -1
        self._counters = {
            "prepare": 0,
            "prepare_failed": 0,
            "start": 0,
            "stop": 0,
            "hardware_required_blocks": 0,
            "decoder_failures": 0,
            "frames_out": 0,
            "audio_failures": 0,
            "video_failures": 0,
            "confirm_ok": 0,
            "confirm_failed": 0,
            "eof": 0,
        }

    # ---- 관찰자(기존 서버 읽기 전용 브리지) -----------------------------
    def set_legacy_observer(self, fn):
        with self._lock:
            self._legacy_observer = fn if callable(fn) else None
            return self._legacy_observer is not None

    # ---- 가용성 ---------------------------------------------------------
    @property
    def state(self):
        with self._lock:
            return self._state

    def available(self) -> bool:
        """이 파이프라인이 실제로 송출 확인까지 갈 수 있는지(FFmpeg+디코더)."""
        if self.decoder_factory is None:
            return False
        if self._hardware_available is not None:
            try:
                return bool(self._hardware_available())
            except Exception:
                return False
        try:
            return bool(self.backend.available())
        except Exception:
            return False

    def _spec_for(self, item=None) -> DecoderSpec:
        item = dict(item or self._item or {})
        path = str(item.get("path") or "")
        name = str(item.get("name") or path or "item")
        start = item.get("trimStart")
        end = item.get("trimEnd")
        try:
            start = float(start or 0.0)
        except (TypeError, ValueError):
            start = 0.0
        try:
            end = float(end) if end not in (None, "") else None
        except (TypeError, ValueError):
            end = None
        info = dict(item.get("info") or {})
        live = str(item.get("source") or "") in LIVE_SOURCES
        if live:
            input_args = ["-fflags", "nobuffer", "-flags", "low_delay",
                          "-probesize", "1000000", "-analyzeduration",
                          "1000000"]
            has_audio = True
        else:
            input_args = clip_decoder_args(path, start, end) if path else []
            has_audio = bool(info.get("audio")) if info else True
        return DecoderSpec(
            name=name, input_args=input_args, std=dict(self.std),
            has_audio=has_audio, info=info, deinterlace=(
                should_deinterlace_source(self.std, info)),
            path=path, start=start, end=end, live=live)

    # ---- 준비·시작·정지 -------------------------------------------------
    def prepare(self, item=None, generation=None, item_id=""):
        """디코더를 만들고 시작한다. 실패는 상태로 남기고 ``(False, reason)``."""
        with self._lock:
            self._counters["prepare"] += 1
            if item is not None:
                self._item = dict(item)
            self._item_id = str(item_id or (self._item or {}).get("id")
                              or (self._item or {}).get("path") or "")
            self._generation = generation
            if not self.available():
                self._hardware_required = True
                self._state = "hardware_required"
                if self.decoder_factory is None:
                    self._error = ("HARDWARE_REQUIRED: 미디어 디코더 어댑터가 "
                                   "연결되지 않았습니다")
                else:
                    self._error = ("HARDWARE_REQUIRED: ffmpeg/ffprobe를 찾지 "
                                   "못했습니다")
                self._counters["prepare_failed"] += 1
                self._counters["hardware_required_blocks"] += 1
                return False, self._error
            self._stop_decoder_locked()
            spec = self._spec_for(self._item)
            adapter, err = open_decoder(self.decoder_factory, spec)
            self._decoder = adapter
            ok, msg = adapter.start()
            if not ok:
                self._state = "error"
                self._error = msg or err or "decoder_start_failed"
                self._counters["prepare_failed"] += 1
                self._counters["decoder_failures"] += 1
                self.audio.set_source(None)
                return False, self._error
            self._hardware_required = False
            self._error = ""
            self._state = "prepared"
            self.video.reset_session()
            self.audio.reset_session(reset_clock=True)
            self.audio.set_source(self._decoder)
            self._frame_index = -1
            return True, ""

    def start(self, item=None, generation=None, owner=None):
        """출력 소유권(영상·오디오 각 1명) 획득 후 재생 상태로."""
        with self._lock:
            owner = str(owner or self.owner)
            if self._decoder is None or self._state in ("idle", "stopped"):
                ok, msg = self.prepare(item, generation=generation)
                if not ok:
                    return False, msg
            ok, reason = self.video.prepare(owner, generation=generation)
            if not ok:
                self._state = "error"
                self._error = reason
                return False, reason
            ok, reason = self.audio.prepare(owner, generation=generation)
            if not ok:
                self.video.stop(owner, reason="audio_owner_conflict")
                self._state = "error"
                self._error = reason
                return False, reason
            self._state = "playing"
            self._counters["start"] += 1
            return True, ""

    def begin(self, item=None, generation=None, item_id="", owner=None):
        """준비 + 시작을 한 번에 (PlayoutEngine executor 진입점)."""
        with self._lock:
            ok, msg = self.prepare(item, generation=generation, item_id=item_id)
            if not ok:
                return False, msg
            return self.start(item, generation=generation, owner=owner)

    def pause(self):
        with self._lock:
            if self._state != "playing":
                return False, "not_playing"
            self._state = "paused"
            return True, ""

    def resume(self):
        with self._lock:
            if self._state != "paused":
                return False, "not_paused"
            self._state = "playing"
            return True, ""

    def stop(self, owner=None, reason: str = "released"):
        with self._lock:
            owner = str(owner) if owner is not None else None
            audio_ok, audio_reason = self.audio.stop(owner, reason=reason)
            video_ok, video_reason = self.video.stop(owner, reason=reason)
            self._stop_decoder_locked()
            self.video.reset_session()
            self.audio.reset_session(reset_clock=True)
            self._state = "stopped"
            self._counters["stop"] += 1
            if not audio_ok:
                return False, audio_reason
            if not video_ok:
                return False, video_reason
            return True, ""

    def _stop_decoder_locked(self):
        dec, self._decoder = self._decoder, None
        if dec is not None:
            try:
                dec.stop()
            except Exception:
                pass
        try:
            self.audio.set_source(None)
        except Exception:
            pass

    # ---- 출력 확인 ------------------------------------------------------
    def confirm_output(self):
        """``(ok, reason)`` — 실제 출력(파이프라인) 준비·단일 소유 확인."""
        with self._lock:
            if self._state == "hardware_required" or self._hardware_required:
                self._counters["confirm_failed"] += 1
                return False, "media_hardware_required"
            if self._state in ("idle", "error", "stopped", "prepared"):
                self._counters["confirm_failed"] += 1
                return False, (f"media_{self._state}"
                               if self._state != "prepared"
                               else "media_not_started")
            if self._state != "playing":
                self._counters["confirm_failed"] += 1
                return False, "media_not_playing"
            dec = self._decoder
            if dec is None or getattr(dec, "failed", False):
                self._counters["confirm_failed"] += 1
                return False, "media_decoder_unavailable"
            if not dec.alive:
                self._counters["confirm_failed"] += 1
                return False, "media_decoder_not_alive"
            v_owner = self.video.owner
            a_owner = self.audio.owner
            if v_owner is None or a_owner is None:
                self._counters["confirm_failed"] += 1
                return False, "media_ownership_missing"
            if v_owner != a_owner:
                self._counters["confirm_failed"] += 1
                return False, "media_owner_mismatch"
            self._counters["confirm_ok"] += 1
            return True, ""

    def confirm_stopped(self):
        with self._lock:
            if self._decoder is not None and getattr(self._decoder, "alive", False):
                return False, "media_decoder_alive"
            if self.video.owner is not None or self.audio.owner is not None:
                return False, "media_ownership_held"
            return True, ""

    # ---- 프레임 진행(시뮬레이션·실시간 공통) ----------------------------
    def step(self, frame_idx=None, *, timeout: float = 0.02,
             include_data: bool = False):
        """한 프레임 분량을 파이프라인으로 흘려보낸다.

        영상(디코더→검증→sink)과 오디오(누적 보정→정확한 샘플 수)를 같은
        프레임 번호로 내보내고 립싱크 계측값을 남긴다.
        """
        with self._lock:
            if self._state not in ("playing", "paused"):
                return {"ok": False, "reason": "not_playing"}
            idx = self._frame_index + 1 if frame_idx is None else int(frame_idx)
            src = self._decoder if self._state == "playing" else None
            vframe, vinfo = self.video.pull_frame(idx, source=src,
                                                  timeout=timeout)
            if vinfo.get("from") == "eof" and src is not None:
                self._counters["eof"] += 1
            ares = self.audio.publish_frame(idx, None, owner=self.video.owner)
            if not ares.get("ok"):
                self._counters["audio_failures"] += 1
                return {"ok": False, "reason": ares.get("reason", "audio_failed"),
                        "frame_idx": idx}
            vres = self.video.publish(idx, vframe, audio=ares.get("data"))
            if not vres.get("ok"):
                self._counters["video_failures"] += 1
                return {"ok": False, "reason": vres.get("reason", "video_failed"),
                        "frame_idx": idx}
            self._frame_index = idx
            self._counters["frames_out"] += 1
            out = {
                "ok": True,
                "frame_idx": idx,
                "video_from": vinfo.get("from", ""),
                "frame_bytes": vres.get("bytes", 0),
                "samples": ares.get("samples", 0),
                "audio_bytes": ares.get("bytes", 0),
                "published": vres.get("published", False),
                "lipsync": ares.get("lipsync"),
            }
            if include_data:
                out["frame"] = vframe
                out["audio"] = ares.get("data", b"")
            return out

    # ---- 조회 -----------------------------------------------------------
    def drift_report(self):
        with self._lock:
            return {
                "clock": "time.monotonic",
                "drift": self.audio.drift_snapshot(),
                "lipsync": self.audio.lipsync.snapshot(),
            }

    def _legacy_snapshot(self):
        fn = self._legacy_observer
        if not callable(fn):
            return None
        try:
            data = fn()
            return data if isinstance(data, dict) else None
        except Exception as exc:
            return {"error": str(exc)}

    def snapshot(self):
        with self._lock:
            dec = self._decoder.status() if self._decoder is not None else None
            available = self.available()
            return {
                "phase": PHASE4_PHASE,
                "name": self.name,
                "state": self._state,
                "available": bool(available),
                "hardware_required": bool(self._hardware_required
                                           or not available),
                "hardware_note": HARDWARE_REQUIRED_MESSAGE,
                "error": self._error,
                "owner": self.owner,
                "item_id": self._item_id,
                "generation": self._generation,
                "frame_index": self._frame_index,
                "decoder": dec,
                "video": self.video.snapshot(),
                "audio": self.audio.snapshot(),
                "lipsync": self.audio.lipsync.snapshot(),
                "drift": self.audio.drift_snapshot(),
                "backend": self.backend.status(),
                "counters": dict(self._counters),
                "legacy": self._legacy_snapshot(),
                "clock": "time.monotonic",
            }


__all__ = [
    "PHASE4_PHASE",
    "HARDWARE_REQUIRED_MESSAGE",
    "MediaPipeline",
]
