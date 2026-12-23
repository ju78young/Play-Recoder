"""Audio Pipeline — 오디오 샘플 누적 보정·립싱크 계측·단일 소유권 (Phase 4).

역할
----
- **샘플 누적 보정**: 29.97fps(``30000/1001``) · 48000Hz 에서 프레임당
  ``48000/29.97 = 1601.6`` 샘플을 그대로 고정하면 드리프트가 쌓인다. 기존
  ``server.audio_samples_to_send`` 와 같은 누적 이론값(``round``) 기준으로 이번
  프레임에 보낼 샘플 수를 계산해 누적 오차를 ±1 샘플 안에 둔다
  (:class:`AudioSampleClock`).
- **오디오 중복·드롭 방지 / 단일 소유권**: 한 번에 소유자(owner) 1명만 오디오를
  준비·송출할 수 있고, 이미 보낸 프레임 번호를 다시 보내면 차단한다
  (:class:`AudioPipeline`).
- **립싱크 계측**: 단조 시계(``time.monotonic()``)만 사용해 프레임별 영상
  타임스탬프·오디오 타임스탬프 오프셋(ms)과 샘플 드리프트를 기록한다
  (:class:`LipsyncTracker`). 월클락은 쓰지 않는다.
- 실제 소리 디코딩은 :class:`~app.media.decoder.AudioSource` (기존
  ``server.RawDecoder`` 어댑터)가 맡는다. 소스가 없으면 무음으로 채운다.
"""
from __future__ import annotations

import math
import threading
import time
from collections import deque

from .ffmpeg_backend import (
    AUDIO_BYTES_PER_SAMPLE,
    AUDIO_RATE,
    DEFAULT_STANDARD,
    PROGRAM_STANDARDS,
    audio_samples_to_send,
    ideal_audio_samples,
)


def silence(samples: int) -> bytes:
    """s16le 스테레오 무음 (기존 server.silence 와 동일)."""
    return b"\x00\x00\x00\x00" * max(0, int(samples))


def audio_peak_dbfs(chunk, channels: int = 2, floor_db: float = -60.0):
    """s16le PCM 한 덩어리의 채널별 peak dBFS [L, R] (기존 server 와 동일)."""
    if not chunk or channels <= 0:
        return [floor_db] * channels
    n = len(chunk) // 2
    if n < channels:
        return [floor_db] * channels
    arr = memoryview(chunk[:n * 2]).cast("h")
    peaks = [0] * channels
    frames = n // channels
    step = max(1, frames // 800)
    for f in range(0, frames, step):
        for c in range(channels):
            v = arr[f * channels + c]
            if v < 0:
                v = -v
            if v > peaks[c]:
                peaks[c] = v
    out = []
    for peak in peaks:
        ratio = peak / 32768.0
        db = 20.0 * math.log10(ratio) if ratio > 1e-6 else floor_db
        out.append(round(max(floor_db, min(0.0, db)), 1))
    return out


def audio_peak(chunk) -> float:
    """s16le 스테레오 한 덩어리의 최대 진폭(0.0~1.0) (기존 server 와 동일)."""
    if not chunk:
        return 0.0
    try:
        data = memoryview(chunk)
        n = len(data) // 2
        if n <= 0:
            return 0.0
        big = 32768.0
        peak = 0
        arr = memoryview(data[:n * 2]).cast("h")
        step = max(1, n // 800)
        for i in range(0, n, step):
            v = arr[i]
            if v < 0:
                v = -v
            if v > peak:
                peak = v
        return min(1.0, peak / big)
    except Exception:
        return 0.0


def crossfade_audio(old: bytes, new: bytes, fade_ms: float = 20) -> bytes:
    """TAKE 순간 20ms 크로스페이드 (기존 server.crossfade_audio 와 동일)."""
    if not old or not new or old == new:
        return new
    fade = int(AUDIO_RATE * fade_ms / 1000) * 4
    n = min(len(old), len(new), fade) // 4
    if n <= 0:
        return new
    try:
        from array import array
        a = array("h")
        a.frombytes(old[:n * 4])
        b = array("h")
        b.frombytes(new[:n * 4])
        out = array("h")
        for i in range(n):
            w = i / max(1, n - 1)
            out.append(int(a[2 * i] * (1 - w) + b[2 * i] * w))
            out.append(int(a[2 * i + 1] * (1 - w) + b[2 * i + 1] * w))
        return out.tobytes() + new[n * 4:]
    except Exception:
        return new


class AudioSampleClock:
    """프레임별 오디오 샘플 수 누적 보정기 (기존 ``audio_samples_to_send`` 수식).

    - ``next_frame(frame_idx)``: 같은/지난 프레임 번호는 중복으로 차단하고,
      새 프레임이면 누적 이론값과의 차이만큼 샘플 수를 돌려준다.
    - ``drift_samples()``: 누적 보정 결과와 이상값(실수)의 차이(샘플).
      누적 오차는 항상 ±0.5 샘플 이내다(반올림).
    """

    def __init__(self, std=None, rate: int = AUDIO_RATE,
                 clock=time.monotonic):
        self.std = dict(std or PROGRAM_STANDARDS[DEFAULT_STANDARD])
        self.rate = int(rate)
        self._clock = clock
        self._lock = threading.RLock()
        self._sent = 0
        self._last_frame = -1
        self._last_count = 0
        self._started_at = None
        self._clock_origin = None
        self._counters = {
            "frames": 0,
            "samples": 0,
            "duplicate_blocked": 0,
            "out_of_order_blocked": 0,
            "gaps": 0,
        }

    def reset(self):
        with self._lock:
            self._sent = 0
            self._last_frame = -1
            self._last_count = 0
            self._started_at = None
            self._clock_origin = None
            self._counters = {k: 0 for k in self._counters}

    def next_frame(self, frame_idx: int):
        """``(count, ok, reason)`` — 이번 프레임에 보낼 샘플 수."""
        with self._lock:
            try:
                idx = int(frame_idx)
            except (TypeError, ValueError):
                return 0, False, "invalid_frame_index"
            if idx <= self._last_frame:
                if idx == self._last_frame:
                    self._counters["duplicate_blocked"] += 1
                    return 0, False, "duplicate_frame"
                self._counters["out_of_order_blocked"] += 1
                return 0, False, "out_of_order_frame"
            if self._last_frame >= 0 and idx > self._last_frame + 1:
                self._counters["gaps"] += idx - self._last_frame - 1
            count, sent = audio_samples_to_send(self.std, idx, self._sent)
            self._sent = sent
            self._last_frame = idx
            self._last_count = count
            if self._clock_origin is None:
                self._clock_origin = self._clock()
            self._started_at = self._clock()
            self._counters["frames"] += 1
            self._counters["samples"] += count
            return count, True, ""

    # ---- 조회 -----------------------------------------------------------
    @property
    def sent_samples(self) -> int:
        with self._lock:
            return self._sent

    @property
    def last_frame(self) -> int:
        with self._lock:
            return self._last_frame

    def ideal_samples(self, frame_idx: int) -> float:
        return ideal_audio_samples(self.std, frame_idx)

    def drift_samples(self, frame_idx=None) -> float:
        """누적 보정값 - 이상값(샘플). ±0.5 이내여야 한다."""
        with self._lock:
            idx = self._last_frame if frame_idx is None else int(frame_idx)
            if idx < 0:
                return 0.0
            return self._sent - self.ideal_samples(idx)

    def rounded_drift_samples(self, frame_idx=None) -> int:
        """누적 보정값 - 반올림 목표값(정수 샘플). 0 이어야 한다."""
        with self._lock:
            idx = self._last_frame if frame_idx is None else int(frame_idx)
            if idx < 0:
                return 0
            target = round(self.ideal_samples(idx))
            return self._sent - target

    def snapshot(self):
        with self._lock:
            return {
                "rate": self.rate,
                "num": self.std["num"],
                "den": self.std["den"],
                "frames": self._counters["frames"],
                "last_frame": self._last_frame,
                "samples_sent": self._sent,
                "last_frame_samples": self._last_count,
                "drift_samples": round(self.drift_samples(), 6),
                "rounded_drift_samples": self.rounded_drift_samples(),
                "counters": dict(self._counters),
                "started_at": self._started_at,
                "clock": "time.monotonic",
            }


class LipsyncTracker:
    """단조 시계 기반 A/V 립싱크·샘플 드리프트 계측기.

    ``note(frame_idx, samples_published)`` 는 그 프레임이 실제로 나간
    단조 시각(``time.monotonic()``)과 누적 오디오 샘플 수를 기록한다.
    - 영상 타임스탬프: ``(frame_idx + 1) * den / num`` 초(프레임 끝 기준)
    - 오디오 타임스탬프: ``samples_published / rate`` 초
    - ``offset_ms`` = (오디오 - 영상) * 1000
    - ``drift_samples`` = 샘플 수 - 이상 누적값
    """

    def __init__(self, std=None, rate: int = AUDIO_RATE,
                 clock=time.monotonic, history_limit: int = 64):
        self.std = dict(std or PROGRAM_STANDARDS[DEFAULT_STANDARD])
        self.rate = int(rate)
        self._clock = clock
        self._lock = threading.RLock()
        self._limit = max(1, int(history_limit))
        self._history = deque(maxlen=self._limit)
        self._last_ts = None
        self._count = 0
        self._max_abs_offset_ms = 0.0
        self._max_abs_drift_samples = 0.0

    def note(self, frame_idx: int, samples_published: int, *,
             timestamp=None, source: str = "pipeline"):
        with self._lock:
            idx = int(frame_idx)
            samples = int(samples_published)
            ts = float(self._clock() if timestamp is None else timestamp)
            if self._last_ts is not None and ts < self._last_ts:
                ts = self._last_ts          # 단조 시계 보호
            self._last_ts = ts
            num, den = self.std["num"], self.std["den"]
            video_ts = (idx + 1) * den / num
            audio_ts = samples / self.rate
            ideal = ideal_audio_samples(self.std, idx)
            drift = samples - ideal
            offset_ms = (audio_ts - video_ts) * 1000.0
            rec = {
                "frame_idx": idx,
                "timestamp": ts,
                "video_ts": round(video_ts, 6),
                "audio_ts": round(audio_ts, 6),
                "samples_published": samples,
                "ideal_samples": round(ideal, 6),
                "drift_samples": round(drift, 6),
                "offset_ms": round(offset_ms, 6),
                "source": source,
            }
            self._history.append(rec)
            self._count += 1
            self._max_abs_offset_ms = max(self._max_abs_offset_ms,
                                          abs(offset_ms))
            self._max_abs_drift_samples = max(self._max_abs_drift_samples,
                                              abs(drift))
            return dict(rec)

    def snapshot(self):
        with self._lock:
            return {
                "clock": "time.monotonic",
                "rate": self.rate,
                "measurements": self._count,
                "max_abs_offset_ms": round(self._max_abs_offset_ms, 6),
                "max_abs_drift_samples": round(self._max_abs_drift_samples, 6),
                "last": (dict(self._history[-1]) if self._history else None),
                "history": [dict(r) for r in self._history],
            }

    def reset(self):
        with self._lock:
            self._history.clear()
            self._last_ts = None
            self._count = 0
            self._max_abs_offset_ms = 0.0
            self._max_abs_drift_samples = 0.0


class AudioPipeline:
    """오디오 출력 파이프라인 — 단일 소유권·중복 차단·샘플 누적 보정 보장.

    - ``prepare(owner)``: 오디오 출력 소유권을 단일 소유자에게 부여한다. 다른
      소유자가 살아 있으면 ``audio_owner_conflict`` 로 거부(fail-closed).
    - ``publish_frame(frame_idx, chunk=None)``: 정확한 샘플 수(누적 보정)만큼의
      PCM(s16le 스테레오)을 돌려준다. 같은 프레임 번호 재송출은
      ``duplicate_frame`` 으로 차단한다(오디오 중복 송출 0건).
    - ``chunk=None`` 이면 소스(디코더)에서 읽고, 없으면 무음으로 채운다.
    """

    name = "audio_pipeline"

    def __init__(self, std=None, *, rate: int = AUDIO_RATE,
                 clock=time.monotonic, source=None, history_limit: int = 64):
        self.std = dict(std or PROGRAM_STANDARDS[DEFAULT_STANDARD])
        self.rate = int(rate)
        self._clock = clock
        self._lock = threading.RLock()
        self.source = source
        self.clock = AudioSampleClock(self.std, rate=rate, clock=clock)
        self.lipsync = LipsyncTracker(self.std, rate=rate, clock=clock,
                                      history_limit=history_limit)
        self._owner = None
        self._generation = None
        self._active = False
        self._last_frame = -1
        self._counters = {
            "frames": 0,
            "samples": 0,
            "silence_frames": 0,
            "short_padded": 0,
            "trimmed": 0,
            "source_reads": 0,
            "duplicate_blocked": 0,
            "not_owner_blocked": 0,
            "not_prepared_blocked": 0,
            "owner_conflicts": 0,
            "out_of_order_blocked": 0,
            "publish_blocked": 0,
        }

    # ---- 소유권 ---------------------------------------------------------
    @property
    def owner(self):
        with self._lock:
            return self._owner

    def owns_audio(self, owner=None) -> bool:
        with self._lock:
            if self._owner is None:
                return False
            return owner is None or self._owner == owner

    def prepare(self, owner=None, generation=None):
        """오디오 출력 소유권 획득(단일 소유자). ``(ok, reason)``."""
        owner = str(owner or "playout")
        with self._lock:
            if self._owner is not None and self._owner != owner:
                self._counters["owner_conflicts"] += 1
                return False, "audio_owner_conflict"
            self._owner = owner
            self._generation = generation
            self._active = True
            return True, ""

    def stop(self, owner=None, reason: str = "released"):
        """오디오 출력 소유권 해제. 다른 소유자는 해제할 수 없다."""
        with self._lock:
            if self._owner is None:
                self._active = False
                return True, ""
            if owner is not None and str(owner) != self._owner:
                self._counters["not_owner_blocked"] += 1
                return False, "not_audio_owner"
            self._owner = None
            self._active = False
            return True, ""

    def set_source(self, source):
        with self._lock:
            self.source = source
            return True

    def reset_session(self, reset_clock: bool = False):
        """새 재생 세션 시작: 프레임 번호 연속성 초기화(소유권은 유지)."""
        with self._lock:
            self._last_frame = -1
            if reset_clock:
                self.clock.reset()
                self.lipsync.reset()

    # ---- 샘플 산출 ------------------------------------------------------
    def publish_frame(self, frame_idx: int, chunk=None, *, owner=None,
                      timestamp=None, source=None):
        """한 프레임 분량의 오디오를 확정해 돌려준다.

        반환 dict: ``{ok, frame_idx, samples, bytes, data, reason, lipsync}``
        """
        with self._lock:
            if self._owner is None:
                self._counters["not_prepared_blocked"] += 1
                self._counters["publish_blocked"] += 1
                return {"ok": False, "reason": "audio_not_prepared",
                        "frame_idx": frame_idx, "samples": 0, "bytes": 0,
                        "data": b""}
            if owner is not None and str(owner) != self._owner:
                self._counters["not_owner_blocked"] += 1
                self._counters["publish_blocked"] += 1
                return {"ok": False, "reason": "not_audio_owner",
                        "frame_idx": frame_idx, "samples": 0, "bytes": 0,
                        "data": b""}
            try:
                idx = int(frame_idx)
            except (TypeError, ValueError):
                self._counters["publish_blocked"] += 1
                return {"ok": False, "reason": "invalid_frame_index",
                        "frame_idx": frame_idx, "samples": 0, "bytes": 0,
                        "data": b""}
            if idx <= self._last_frame:
                if idx == self._last_frame:
                    self._counters["duplicate_blocked"] += 1
                    why = "duplicate_frame"
                else:
                    self._counters["out_of_order_blocked"] += 1
                    why = "out_of_order_frame"
                self._counters["publish_blocked"] += 1
                return {"ok": False, "reason": why,
                        "frame_idx": idx, "samples": 0, "bytes": 0, "data": b""}
            count, ok, reason = self.clock.next_frame(idx)
            if not ok:
                self._counters["publish_blocked"] += 1
                return {"ok": False, "reason": reason, "frame_idx": idx,
                        "samples": 0, "bytes": 0, "data": b""}
            need = count * AUDIO_BYTES_PER_SAMPLE
            src = source if source is not None else self.source
            data = None
            if chunk is None and src is not None:
                try:
                    if callable(src):
                        data = src(count)
                    elif callable(getattr(src, "take_audio", None)):
                        data = src.take_audio(count)
                    self._counters["source_reads"] += 1
                except Exception:
                    data = None
            if data is None:
                if chunk is None:
                    self._counters["silence_frames"] += 1
                data = chunk if chunk is not None else silence(count)
            data = bytes(data)
            if len(data) < need:
                data += b"\x00" * (need - len(data))
                self._counters["short_padded"] += 1
            elif len(data) > need:
                data = data[:need]
                self._counters["trimmed"] += 1
            self._last_frame = idx
            self._counters["frames"] += 1
            self._counters["samples"] += count
            rec = self.lipsync.note(idx, self.clock.sent_samples,
                                    timestamp=timestamp, source=self.name)
            return {"ok": True, "frame_idx": idx, "samples": count,
                    "bytes": need, "data": data, "reason": "",
                    "lipsync": rec}

    # ---- 조회 -----------------------------------------------------------
    def drift_snapshot(self):
        with self._lock:
            return {
                "samples_sent": self.clock.sent_samples,
                "last_frame": self.clock.last_frame,
                "drift_samples": round(self.clock.drift_samples(), 6),
                "rounded_drift_samples": self.clock.rounded_drift_samples(),
                "frames": self._counters["frames"],
                "rate": self.rate,
                "num": self.std["num"],
                "den": self.std["den"],
            }

    def snapshot(self):
        with self._lock:
            return {
                "name": self.name,
                "owner": self._owner,
                "active": bool(self._active),
                "generation": self._generation,
                "last_frame": self._last_frame,
                "source": bool(self.source is not None),
                "sample_clock": self.clock.snapshot(),
                "drift": self.drift_snapshot(),
                "lipsync": self.lipsync.snapshot(),
                "counters": dict(self._counters),
                "clock": "time.monotonic",
            }


__all__ = [
    "AudioSampleClock",
    "LipsyncTracker",
    "AudioPipeline",
    "silence",
    "audio_peak_dbfs",
    "audio_peak",
    "crossfade_audio",
]
