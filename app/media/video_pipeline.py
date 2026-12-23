"""Video Pipeline — 영상 프레임 검증·보관·게시 (Phase 4).

역할
----
- 방송 표준(예: 1080i59.94 = 1920x1080 uyvy422)의 한 프레임 바이트 수
  (``4,147,200``)를 기준으로 프레임 크기를 검증한다. 크기가 다르면 게시하지
  않고 ``invalid_frame_size`` 로 차단한다(fail-closed).
- 디코더(:class:`~app.media.decoder.FrameSource`)에서 프레임을 당겨오고, 아직
  프레임이 없으면 마지막 정상 프레임(hold) 또는 검정 프레임(uyvy422
  ``[128,16,128,16]``, 기존 ``server._black_frame`` 과 동일)을 유지한다.
- 오디오 소유권과 별개로 영상 출력 소유자(owner) 1명만 게시할 수 있다.
- 실제 프레임 배포는 ``ProgramBus`` 같은 sink(``publish(frame, audio)``)에
  위임한다. 이 모듈은 버스·스레드를 새로 만들지 않는다.
"""
from __future__ import annotations

import threading
import time

from .ffmpeg_backend import (
    DEFAULT_STANDARD,
    PROGRAM_STANDARDS,
    program_frame_bytes,
)


class VideoPipeline:
    """영상 파이프라인 — 프레임 크기 검증·hold/black 유지·단일 소유권."""

    name = "video_pipeline"

    def __init__(self, std=None, *, clock=time.monotonic, sink=None):
        self.std = dict(std or PROGRAM_STANDARDS[DEFAULT_STANDARD])
        self._clock = clock
        self._lock = threading.RLock()
        self.sink = sink
        self.frame_bytes = program_frame_bytes(self.std)
        self._black = bytes([128, 16, 128, 16]) * (
            self.std["w"] * self.std["h"] // 2)
        self._hold = None
        self._owner = None
        self._generation = None
        self._active = False
        self._last_frame = -1
        self._counters = {
            "frames_published": 0,
            "bytes_published": 0,
            "source_reads": 0,
            "source_empty": 0,
            "eof_frames": 0,
            "hold_frames": 0,
            "black_frames": 0,
            "invalid_frames": 0,
            "duplicate_blocked": 0,
            "not_owner_blocked": 0,
            "not_prepared_blocked": 0,
            "owner_conflicts": 0,
            "sink_errors": 0,
        }

    # ---- 소유권 ---------------------------------------------------------
    @property
    def owner(self):
        with self._lock:
            return self._owner

    def owns_video(self, owner=None) -> bool:
        with self._lock:
            if self._owner is None:
                return False
            return owner is None or self._owner == owner

    def prepare(self, owner=None, generation=None):
        owner = str(owner or "playout")
        with self._lock:
            if self._owner is not None and self._owner != owner:
                self._counters["owner_conflicts"] += 1
                return False, "video_owner_conflict"
            self._owner = owner
            self._generation = generation
            self._active = True
            return True, ""

    def stop(self, owner=None, reason: str = "released"):
        with self._lock:
            if self._owner is None:
                self._active = False
                return True, ""
            if owner is not None and str(owner) != self._owner:
                self._counters["not_owner_blocked"] += 1
                return False, "not_video_owner"
            self._owner = None
            self._active = False
            return True, ""

    def reset_session(self):
        with self._lock:
            self._last_frame = -1
            self._hold = None

    # ---- 프레임 ---------------------------------------------------------
    def black_frame(self) -> bytes:
        return self._black

    @property
    def hold_frame(self):
        with self._lock:
            return self._hold

    def validate_frame(self, frame):
        """``(ok, reason)`` — 정확히 ``frame_bytes`` 바이트인지."""
        if frame is None:
            return False, "missing_frame"
        try:
            size = len(frame)
        except Exception:
            return False, "invalid_frame"
        if size != self.frame_bytes:
            return False, f"invalid_frame_size:{size}!={self.frame_bytes}"
        return True, ""

    def pull_frame(self, frame_idx: int, source=None, timeout: float = 0.02):
        """소스에서 프레임 한 장을 꺼낸다. 실패·EOF 는 hold/black 으로 대체.

        반환: ``(frame, info)`` — info = {from: source|hold|black|eof, ok}
        """
        frame = None
        src_kind = "black"
        with self._lock:
            if source is not None:
                self._counters["source_reads"] += 1
                try:
                    fn = getattr(source, "take_frame", None)
                    frame = fn(timeout) if callable(fn) else None
                except Exception:
                    frame = None
            if frame is not None:
                ok, reason = self.validate_frame(frame)
                if ok:
                    src_kind = "source"
                    self._hold = frame
                else:
                    with self._lock:
                        self._counters["invalid_frames"] += 1
                    frame = None
            if frame is None and source is not None:
                self._counters["source_empty"] += 1
                try:
                    if getattr(source, "eof", False):
                        self._counters["eof_frames"] += 1
                        src_kind = "eof"
                except Exception:
                    pass
            if frame is None:
                if self._hold is not None:
                    frame = self._hold
                    if src_kind != "eof":
                        src_kind = "hold"
                        self._counters["hold_frames"] += 1
                else:
                    frame = self._black
                    if src_kind != "eof":
                        src_kind = "black"
                        self._counters["black_frames"] += 1
            return frame, {"from": src_kind, "ok": True}

    def publish(self, frame_idx: int, frame, audio=None, *, owner=None):
        """프레임을 검증하고 sink 로 게시한다. 실패는 상태로 남긴다(fail-closed)."""
        with self._lock:
            if self._owner is None:
                self._counters["not_prepared_blocked"] += 1
                return {"ok": False, "reason": "video_not_prepared",
                        "frame_idx": frame_idx, "bytes": 0, "published": False}
            if owner is not None and str(owner) != self._owner:
                self._counters["not_owner_blocked"] += 1
                return {"ok": False, "reason": "not_video_owner",
                        "frame_idx": frame_idx, "bytes": 0, "published": False}
            try:
                idx = int(frame_idx)
            except (TypeError, ValueError):
                return {"ok": False, "reason": "invalid_frame_index",
                        "frame_idx": frame_idx, "bytes": 0, "published": False}
            if idx <= self._last_frame:
                self._counters["duplicate_blocked"] += 1
                return {"ok": False,
                        "reason": ("duplicate_frame"
                                   if idx == self._last_frame
                                   else "out_of_order_frame"),
                        "frame_idx": idx, "bytes": 0, "published": False}
            ok, reason = self.validate_frame(frame)
            if not ok:
                self._counters["invalid_frames"] += 1
                return {"ok": False, "reason": reason, "frame_idx": idx,
                        "bytes": 0, "published": False}
            published = False
            if self.sink is not None:
                try:
                    if callable(self.sink):
                        self.sink(frame, audio)
                    elif callable(getattr(self.sink, "publish", None)):
                        self.sink.publish(frame, audio)
                    published = True
                except Exception as exc:
                    self._counters["sink_errors"] += 1
                    return {"ok": False, "reason": f"sink_error: {exc}",
                            "frame_idx": idx, "bytes": 0, "published": False}
            self._hold = frame
            self._last_frame = idx
            self._counters["frames_published"] += 1
            self._counters["bytes_published"] += len(frame)
            return {"ok": True, "frame_idx": idx, "bytes": len(frame),
                    "published": bool(published), "reason": ""}

    def snapshot(self):
        with self._lock:
            return {
                "name": self.name,
                "owner": self._owner,
                "active": bool(self._active),
                "generation": self._generation,
                "width": self.std["w"],
                "height": self.std["h"],
                "frame_bytes": self.frame_bytes,
                "fps": f"{self.std['num']}/{self.std['den']}",
                "last_frame": self._last_frame,
                "has_hold_frame": self._hold is not None,
                "sink": bool(self.sink is not None),
                "counters": dict(self._counters),
            }


__all__ = ["VideoPipeline"]
