"""Frame Queue — drop-oldest 비차단 프레임 큐 (Preview Engine, Phase 5).

미리보기(.브라우저 화면)는 PGM 송출과 **분리**되어야 한다. 느린 소비자(브라우저·
저속 클라이언트)가 있어도 생산자(PGM·디코더)가 막히지 않도록, 큐가 가득 차면
**가장 오래된 프레임을 버리고(drop-oldest)** 새 프레임을 넣는다. ``put`` 은 절대
블록하지 않는다.

- ``time.monotonic()`` 단조 시계로 넣은/꺼낸 시각을 기록한다.
- 큐는 채널별로 따로 두며, 버린 프레임 수(``drops``)를 정확히 센다.
"""
from __future__ import annotations

import threading
import time
from collections import deque


class FrameQueue:
    """스레드 안전한 유한 drop-oldest 큐 (비차단 put)."""

    name = "FrameQueue"

    def __init__(self, maxsize=8, clock=time.monotonic):
        self.maxsize = max(1, int(maxsize))
        self.clock = clock
        self._lock = threading.RLock()
        self._q = deque()
        self._counters = {"puts": 0, "gets": 0, "drops": 0, "peak": 0,
                          "clears": 0, "rejected": 0}
        self._last_put_at = None
        self._last_get_at = None
        self._last_drop_at = None
        self._last_item_at = None

    def put(self, frame):
        """프레임을 넣는다. 가득 차면 가장 오래된 것을 버린다(절대 블록하지 않음)."""
        with self._lock:
            dropped = False
            if len(self._q) >= self.maxsize:
                self._q.popleft()
                self._counters["drops"] += 1
                self._last_drop_at = self.clock()
                dropped = True
            self._q.append(frame)
            self._counters["puts"] += 1
            self._last_put_at = self.clock()
            self._counters["peak"] = max(self._counters["peak"], len(self._q))
            return {"ok": True, "dropped": dropped, "size": len(self._q),
                    "maxsize": self.maxsize}

    def get(self, timeout=0.0):
        """가장 오래된 프레임을 꺼낸다. 비었으면 None."""
        end = self.clock() + max(0.0, float(timeout or 0.0))
        while True:
            with self._lock:
                if self._q:
                    frame = self._q.popleft()
                    self._counters["gets"] += 1
                    self._last_get_at = self.clock()
                    self._last_item_at = self._last_get_at
                    return frame
            if self.clock() >= end:
                return None
            time.sleep(0.001)

    def get_nowait(self):
        with self._lock:
            if not self._q:
                return None
            frame = self._q.popleft()
            self._counters["gets"] += 1
            self._last_get_at = self.clock()
            self._last_item_at = self._last_get_at
            return frame

    def drain(self, limit=None):
        """큐에 있는 프레임을 오래된 순서로 꺼낸다(limit 없으면 전부)."""
        out = []
        with self._lock:
            while self._q and (limit is None or len(out) < int(limit)):
                out.append(self._q.popleft())
                self._counters["gets"] += 1
                self._last_get_at = self.clock()
                self._last_item_at = self._last_get_at
        return out

    def latest(self):
        """가장 최근 프레임을 복사 없이 참조만 돌려준다(없으면 None)."""
        with self._lock:
            return self._q[-1] if self._q else None

    def clear(self):
        with self._lock:
            n = len(self._q)
            self._q.clear()
            self._counters["clears"] += 1
            return n

    def qsize(self):
        with self._lock:
            return len(self._q)

    def empty(self):
        return self.qsize() == 0

    def full(self):
        with self._lock:
            return len(self._q) >= self.maxsize

    def snapshot(self):
        with self._lock:
            size = len(self._q)
            return {
                "name": self.name,
                "maxsize": self.maxsize,
                "size": size,
                "empty": size == 0,
                "full": size >= self.maxsize,
                "drop_oldest": True,
                "blocking": False,
                "counters": dict(self._counters),
                "last_put_at": self._last_put_at,
                "last_get_at": self._last_get_at,
                "last_drop_at": self._last_drop_at,
                "clock": "time.monotonic",
            }


__all__ = ["FrameQueue"]
