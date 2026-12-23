"""Timeline Tracker — 현재 위치·길이·남은 시간·단조 시계 경과 (Phase 3).

- 항목 구간(``trimStart``/``trimEnd``)과 방송 표준 프레임레이트로 길이를 계산.
- 재생 위치는 **단조 시계(``time.monotonic()``)** 경과로 계산하며 월클락을 쓰지
  않는다. 시계는 시험에서 주입할 수 있다.
- 기존 ``ProgramPlayer`` 의 ``item_frames`` / ``_trim`` / ``status().position``
  계산 규칙과 호환된다(29.97fps = 30000/1001).
"""
from __future__ import annotations

import threading
import time

from ..core.event_bus import EventBus
from .playlist import clean_trim, is_live_item

EVENT_TIMELINE_UPDATED = "TIMELINE_UPDATED"

DEFAULT_NUM = 30000
DEFAULT_DEN = 1001


class TimelineTracker:
    """재생 타임라인 추적기(프레임 기준 + 단조 시계 경과)."""

    def __init__(self, event_bus=None, *, clock=None, num=DEFAULT_NUM,
                 den=DEFAULT_DEN):
        self.event_bus = event_bus if event_bus is not None else EventBus()
        self._clock = clock if callable(clock) else time.monotonic
        self.num = int(num)
        self.den = int(den)
        self.lock = threading.RLock()
        self.index = -1
        self.item_id = ""
        self.item_name = ""
        self.live = False
        self.total_frames = 0
        self.base_frame = 0
        self.anchor_time = None
        self.playing = False
        self.paused = False
        self.started_at = None
        self.updated_at = None
        self._state = "stopped"   # stopped / playing / paused / standby / ended

    # ---- 계산 도우미(정적) ----------------------------------------------
    @staticmethod
    def trim_bounds(item):
        """항목의 (구간 시작, 구간 끝) 초. 기존 ProgramPlayer._trim 과 같다."""
        if not item:
            return 0.0, None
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

    @classmethod
    def item_frames(cls, item, num=DEFAULT_NUM, den=DEFAULT_DEN):
        if not item:
            return 1
        if is_live_item(item):
            return int(12 * 3600 * num / den)
        start, end = cls.trim_bounds(item)
        dur = max(0.04, end - start) if end else 0.0
        return max(1, int(round(dur * num / den)))

    @classmethod
    def item_duration(cls, item, num=DEFAULT_NUM, den=DEFAULT_DEN):
        if not item or is_live_item(item):
            return 0.0
        return cls.item_frames(item, num, den) * den / num

    # ---- 수명 주기 ------------------------------------------------------
    def begin(self, index, item=None, *, position=0, playing=True, at=None):
        """항목 재생 시작(또는 위치 설정)."""
        now = self._now(at)
        with self.lock:
            self.index = int(index)
            item = item or {}
            self.item_id = str(item.get("id") or item.get("path") or "")
            self.item_name = str(item.get("name") or "")
            self.live = is_live_item(item)
            self.total_frames = self.item_frames(item, self.num, self.den)
            self.base_frame = max(0, min(int(position), self.total_frames - 1))
            self.anchor_time = now
            self.playing = bool(playing)
            self.paused = False
            self.started_at = self.started_at or now
            self.updated_at = now
            self._state = "playing" if playing else "standby"
            snap = self.snapshot(now=now)
        self._publish(EVENT_TIMELINE_UPDATED, self._state, snap)
        return snap

    def update_position(self, frames, *, playing=None, at=None):
        """플레이어가 실제로 내보낸 프레임 위치로 동기화한다."""
        now = self._now(at)
        with self.lock:
            self.base_frame = max(0, min(int(frames), max(0, self.total_frames - 1)))
            self.anchor_time = now
            if playing is not None:
                self.playing = bool(playing)
                if self.playing:
                    self.paused = False
            self.updated_at = now
            if self.playing:
                self._state = "playing"
            elif self.paused:
                self._state = "paused"
            return self.current_frame(now=now)

    def pause(self, at=None):
        now = self._now(at)
        with self.lock:
            if self.playing:
                self.base_frame = self.current_frame(now=now)
                self.playing = False
                self.paused = True
                self.anchor_time = now
                self.updated_at = now
                self._state = "paused"
            return self.current_frame(now=now)

    def resume(self, at=None):
        now = self._now(at)
        with self.lock:
            if not self.playing:
                self.playing = True
                self.paused = False
                self.anchor_time = now
                self.updated_at = now
                self._state = "playing"
            return self.current_frame(now=now)

    def stop(self, at=None):
        now = self._now(at)
        with self.lock:
            self.playing = False
            self.paused = False
            self.base_frame = 0
            self.anchor_time = now
            self.updated_at = now
            self._state = "stopped"
            snap = self.snapshot(now=now)
        self._publish(EVENT_TIMELINE_UPDATED, "stopped", snap)
        return snap

    def set_total(self, item, at=None):
        """구간(trim) 변경 등으로 전체 길이가 바뀌었을 때 다시 계산한다."""
        now = self._now(at)
        with self.lock:
            self.total_frames = self.item_frames(item, self.num, self.den)
            if self.base_frame >= self.total_frames:
                self.base_frame = max(0, self.total_frames - 1)
            self.anchor_time = now
            return self.current_frame(now=now)

    def sync_from_status(self, status):
        """기존 ProgramPlayer ``status()`` 를 타임라인에 비춘다(비침습)."""
        if not isinstance(status, dict):
            return None
        now = self._now(None)
        with self.lock:
            mode = str(status.get("mode") or "")
            duration = float(status.get("duration") or 0.0)
            position = float(status.get("position") or 0.0)
            frames = int(round(position * self.num / self.den))
            total = int(round(duration * self.num / self.den))
            if total > 0:
                self.total_frames = total
            self.base_frame = max(0, min(frames, max(0, self.total_frames - 1)))
            self.anchor_time = now
            self.updated_at = now
            self.live = bool(status.get("live"))
            self.item_name = str(status.get("item") or self.item_name)
            if mode == "play":
                self.playing, self.paused, self._state = True, False, "playing"
            elif mode == "pause":
                self.playing, self.paused, self._state = False, True, "paused"
            elif mode == "standby":
                self.playing, self.paused, self._state = False, False, "standby"
            elif mode == "end-hold":
                self.playing, self.paused, self._state = False, False, "ended"
            elif mode == "stop":
                self.playing, self.paused, self._state = False, False, "stopped"
            return self.snapshot(now=now)

    # ---- 조회 -----------------------------------------------------------
    def current_frame(self, now=None):
        now = self._now(now) if now is not None else self._now(None)
        with self.lock:
            if not self.playing or self.anchor_time is None:
                return self._clamp(self.base_frame)
            elapsed = max(0.0, now - self.anchor_time)
            frames = int(elapsed * self.num / self.den)
            return self._clamp(self.base_frame + frames)

    def elapsed_seconds(self, now=None):
        now = self._now(now) if now is not None else self._now(None)
        with self.lock:
            if not self.playing or self.anchor_time is None:
                return 0.0
            return max(0.0, now - self.anchor_time)

    def position_seconds(self, now=None):
        return self.current_frame(now) * self.den / self.num

    def duration_seconds(self, now=None):
        with self.lock:
            if self.live:
                return 0.0
            return self.total_frames * self.den / self.num

    def remaining_seconds(self, now=None):
        with self.lock:
            if self.live:
                return 0.0
            return max(0.0, (self.total_frames - self.current_frame(now))
                       * self.den / self.num)

    def is_finished(self, now=None):
        with self.lock:
            return (not self.live and self.total_frames > 0
                    and self.current_frame(now) >= self.total_frames - 1)

    def snapshot(self, now=None):
        with self.lock:
            frame = self.current_frame(now)
            pos = frame * self.den / self.num
            dur = 0.0 if self.live else self.total_frames * self.den / self.num
            remain = 0.0 if self.live else max(0.0, dur - pos)
            return {
                "index": self.index,
                "item_id": self.item_id,
                "item": self.item_name,
                "state": self._state,
                "playing": bool(self.playing),
                "paused": bool(self.paused),
                "live": bool(self.live),
                "position_frames": int(frame),
                "total_frames": int(self.total_frames),
                "position": round(pos, 3),
                "duration": round(dur, 3),
                "remain": round(remain, 3),
                "elapsed_monotonic": round(self.elapsed_seconds(now), 3),
                "anchor_time": self.anchor_time,
                "updated_at": self.updated_at,
                "fps_num": self.num,
                "fps_den": self.den,
            }

    # ---- 내부 -----------------------------------------------------------
    def _now(self, at):
        if at is not None:
            return float(at)
        return float(self._clock())

    def _clamp(self, frame):
        if self.total_frames <= 0:
            return 0
        return max(0, min(int(frame), self.total_frames - 1))

    def _publish(self, event, state, snap):
        if self.event_bus is None:
            return None
        return self.event_bus.publish(
            event, engine="playback", state=state,
            item_id=snap.get("item_id", ""),
            index=snap.get("index", -1),
            position=snap.get("position", 0.0),
            remain=snap.get("remain", 0.0))


__all__ = [
    "TimelineTracker",
    "EVENT_TIMELINE_UPDATED",
    "DEFAULT_NUM",
    "DEFAULT_DEN",
]
