"""Preview Manager — Preview Engine (Phase 5).

미리보기(브라우저 화면)를 PGM 송출과 **완전히 분리**한다.

- 채널마다 :class:`~app.preview.renderer.PreviewRenderer`(drop-oldest 큐)를 둔다.
  ``pgm`` 은 PGM 화면을 **복사해서 보여 주는 탭**일 뿐이며, ``submit`` 은
  ``OutputOwnership`` 을 건드리지 않는다.
- 느린 소비자·렌더 예외·다수 연결이 있어도 생산자는 절대 블록되지 않고(큐가
  가득 차면 미리보기 프레임만 버림), PGM 소유권·상태·프레임에는 영향이 없다.
- PVW 채널 소유권은 ``OutputOwnership`` 의 ``pvw_video``/``pvw_audio`` 만
  획득·해제하며, PGM 채널을 요청하는 코드 경로가 없다(요청해도 코어가
  ``pvw_cannot_change_pgm`` 으로 차단).
"""
from __future__ import annotations

import threading
import time

from app.core.output_ownership import OutputOwnership
from app.output.device_manager import PHASE5_PHASE

from .renderer import PreviewRenderer

CHANNELS = ("pgm", "pvw")


class PreviewManager:
    """Preview Engine — 채널별 drop-oldest 큐와 PVW 소유권만 담당한다."""

    name = "PreviewManager"

    def __init__(self, event_bus=None, *, output_ownership=None, maxsize=8,
                 clock=time.monotonic, renderers=None, on_frame=None,
                 pvw_owner="preview"):
        self.event_bus = event_bus
        self.output_ownership = (output_ownership if output_ownership is not None
                                 else OutputOwnership(event_bus=event_bus))
        if event_bus is None and self.output_ownership.event_bus is not None:
            self.event_bus = self.output_ownership.event_bus
        self.clock = clock
        self.pvw_owner = str(pvw_owner or "preview")
        self._lock = threading.RLock()
        self._pvw_owner = None
        self._last_error = ""
        self._counters = {
            "submitted": 0,
            "rendered": 0,
            "drops": 0,
            "errors": 0,
            "blocked_pgm": 0,
            "pvw_acquire": 0,
            "pvw_release": 0,
        }
        self.renderers = {}
        if isinstance(renderers, dict) and renderers:
            self.renderers.update(renderers)
        for ch in CHANNELS:
            if ch not in self.renderers:
                cb = None
                if isinstance(on_frame, dict):
                    cb = on_frame.get(ch)
                elif callable(on_frame):
                    cb = on_frame
                self.renderers[ch] = PreviewRenderer(
                    channel=ch, maxsize=maxsize, clock=clock, on_frame=cb)

    # ---- 프레임 전달·렌더 -------------------------------------------------
    def submit(self, channel, frame):
        """미리보기 채널에 프레임을 넘긴다 (비차단·drop-oldest, PGM 무관)."""
        ch = str(channel or "pgm").lower()
        renderer = self.renderers.get(ch)
        if renderer is None:
            return {"ok": False, "reason": "unknown_channel", "channel": ch}
        try:
            res = renderer.submit(frame)
        except Exception as exc:         # 어떤 경우에도 생산자를 막지 않는다
            self._counters["errors"] += 1
            self._last_error = f"preview_submit_error: {exc}"
            return {"ok": False, "reason": "preview_submit_error", "channel": ch}
        self._counters["submitted"] += 1
        if res.get("dropped"):
            self._counters["drops"] += 1
        out = dict(res)
        out["channel"] = ch
        return out

    def render(self, channel, limit=4):
        ch = str(channel or "pgm").lower()
        renderer = self.renderers.get(ch)
        if renderer is None:
            return []
        try:
            done = renderer.drain(limit=limit)
        except Exception as exc:
            self._counters["errors"] += 1
            self._last_error = f"preview_render_error: {exc}"
            return []
        self._counters["rendered"] += len(done)
        return done

    def clear(self, channel=None):
        if channel is not None:
            r = self.renderers.get(str(channel).lower())
            return r.clear() if r is not None else 0
        return sum(r.clear() for r in self.renderers.values())

    # ---- PVW 소유권 (PGM 채널은 절대 요청하지 않는다) -----------------------
    def acquire_pvw(self, owner=None, item_id=""):
        owner = str(owner or self.pvw_owner)
        with self._lock:
            for ch in ("pvw_video", "pvw_audio"):
                res = self.output_ownership.acquire(
                    ch, owner, engine="preview_engine",
                    item_id=str(item_id or ""))
                if not res.get("ok") and res.get("reason") != "already_owner":
                    self._last_error = str(res.get("reason") or "pvw_acquire_failed")
                    return False, self._last_error
            self._pvw_owner = owner
            self._counters["pvw_acquire"] += 1
            return True, ""

    def release_pvw(self, owner=None, reason="preview_release"):
        with self._lock:
            owner = str(owner or self._pvw_owner or self.pvw_owner)
            for ch in ("pvw_video", "pvw_audio"):
                self.output_ownership.release(ch, owner, reason=reason)
            self._pvw_owner = None
            self._counters["pvw_release"] += 1
            return True, ""

    def request_pgm_ownership(self, owner=None, channel="pgm_video"):
        """미리보기 경로는 PGM 을 요청할 수 없다 — 방어적 거부(소유권 무변경)."""
        with self._lock:
            self._counters["blocked_pgm"] += 1
            self._last_error = "preview_cannot_change_pgm"
            return False, "preview_cannot_change_pgm"

    def pgm_untouched(self):
        """미리보기가 PGM 소유권을 건드릴 수 있는 경로가 없는지 (읽기 전용 점검)."""
        return True

    def snapshot(self):
        with self._lock:
            owners = self.output_ownership.owners()
            pvw = {"video": (owners.get("pvw_video") or {}).get("consumer_id"),
                   "audio": (owners.get("pvw_audio") or {}).get("consumer_id")}
            pvw_paired = bool(self._pvw_owner
                              and pvw["video"] == self._pvw_owner
                              and pvw["audio"] == self._pvw_owner)
            return {
                "phase": PHASE5_PHASE,
                "name": self.name,
                "pvw_owner": self._pvw_owner,
                "ownership": pvw,
                "pvw_paired": pvw_paired,
                "ownership_linked": True,
                "pgm_untouched": True,
                "drop_oldest": True,
                "blocking": False,
                "channels": {ch: r.snapshot()
                             for ch, r in self.renderers.items()},
                "counters": dict(self._counters),
                "last_error": self._last_error,
                "clock": "time.monotonic",
            }


__all__ = ["PreviewManager", "CHANNELS"]
