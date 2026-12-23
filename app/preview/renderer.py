"""Renderer — 미리보기 프레임 소비·렌더 어댑터 (Preview Engine, Phase 5).

:class:`~app.preview.frame_queue.FrameQueue` 에서 프레임을 꺼내 콜백(브라우저·GPU
미리보기 렌더러)으로 넘긴다. 콜백·렌더 예외는 격리해 카운터로만 남기고 밖으로
던지지 않는다 — 미리보기 오류가 PGM·디코더로 전파되지 않는다.
"""
from __future__ import annotations

import time

from .frame_queue import FrameQueue


class PreviewRenderer:
    """drop-oldest 큐를 소비하는 미리보기 렌더러."""

    name = "PreviewRenderer"

    def __init__(self, queue=None, *, channel="pgm", maxsize=8,
                 on_frame=None, clock=time.monotonic, max_frame_bytes=None):
        self.channel = str(channel or "pgm")
        self.queue = queue if queue is not None else FrameQueue(
            maxsize=maxsize, clock=clock)
        self.clock = clock
        self._on_frame = on_frame if callable(on_frame) else None
        self.max_frame_bytes = (int(max_frame_bytes)
                                if max_frame_bytes is not None else None)
        self._counters = {"submitted": 0, "rendered": 0, "errors": 0,
                          "dropped": 0, "rejected": 0, "skipped": 0}
        self._last_error = ""
        self._last_render_at = None

    def submit(self, frame):
        """프레임을 큐에 넣는다(비차단, 가득 차면 drop-oldest)."""
        if self.max_frame_bytes is not None and frame is not None:
            try:
                size = len(frame)
            except TypeError:
                size = 0
            if size > self.max_frame_bytes:
                self._counters["rejected"] += 1
                self._last_error = "frame_too_large"
                return {"ok": False, "reason": "frame_too_large"}
        res = self.queue.put(frame)
        self._counters["submitted"] += 1
        if res.get("dropped"):
            self._counters["dropped"] += 1
        return res

    def render_one(self):
        """프레임 하나를 꺼내 렌더 콜백으로 넘긴다."""
        frame = self.queue.get_nowait()
        if frame is None:
            return {"ok": True, "rendered": False, "reason": "empty"}
        if self._on_frame is not None:
            try:
                self._on_frame(frame)
            except Exception as exc:      # 렌더 예외 격리
                self._counters["errors"] += 1
                self._last_error = f"{type(exc).__name__}: {exc}"
                return {"ok": False, "rendered": False, "reason": "render_error",
                        "error": self._last_error}
        self._counters["rendered"] += 1
        self._last_render_at = self.clock()
        return {"ok": True, "rendered": True, "reason": ""}

    def drain(self, limit=4):
        """최대 ``limit`` 개 프레임을 렌더한다. 0 이하이면 남은 것을 버린다."""
        limit = int(limit)
        if limit <= 0:
            skipped = self.queue.clear()
            self._counters["skipped"] += skipped
            return []
        out = []
        for _ in range(limit):
            res = self.render_one()
            if not res.get("rendered") and res.get("reason") == "empty":
                break
            out.append(res)
            if not res.get("rendered"):
                break
        return out

    def clear(self):
        n = self.queue.clear()
        self._counters["skipped"] += n
        return n

    def snapshot(self):
        return {
            "name": self.name,
            "channel": self.channel,
            "queue": self.queue.snapshot(),
            "dropped": self._counters["dropped"],
            "rendered": self._counters["rendered"],
            "errors": self._counters["errors"],
            "counters": dict(self._counters),
            "last_error": self._last_error,
            "last_render_at": self._last_render_at,
            "clock": "time.monotonic",
        }


__all__ = ["PreviewRenderer"]
