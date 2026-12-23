"""Cue Manager — PVW 큐잉·대기 항목·A/B 슬롯 정책 (Phase 3).

역할
----
- **PVW 큐잉**: 다음 항목을 PVW 슬롯에 올려 첫 화면 준비 상태로 관리한다.
- **A/B 슬롯 정책**: 두 디코더 슬롯(A/B) 중 하나는 PGM(``active``), 다른 하나는
  PVW 역할을 맡는다. ``TAKE`` 는 두 슬롯의 역할만 바꿔 끼운다(출력 포트·
  프로세스는 그대로 → 무블랙 전환).
- **PGM 불침범**: PVW 쪽 큐잉은 PGM 슬롯·재생 상태를 바꾸지 못한다. 같은
  항목을 PGM 과 PVW 에 동시에 세우지 않는다(같은 화면 동시 출력 금지).
- **실제 디코더/출력 작업은 위임**: 이 클래스는 논리 상태와 정책만 다루고,
  실제 ffmpeg/DeckLink 작업은 기존 ``ProgramPlayer`` 어댑터(콜백)에 맡긴다.
- 모든 비동기 준비 결과에는 토큰(``token``/``generation``)이 붙으며, 낡은
  결과(토큰 불일치)는 폐기한다.
"""
from __future__ import annotations

import threading
import time

from ..core.event_bus import EventBus

EVENT_CUE_REQUESTED = "CUE_REQUESTED"
EVENT_CUE_READY = "CUE_READY"
EVENT_CUE_FAILED = "CUE_FAILED"
EVENT_CUE_CLEARED = "CUE_CLEARED"
EVENT_TAKE_EXECUTED = "TAKE_EXECUTED"

SLOTS = ("A", "B")


def _as_result(result):
    """어댑터 콜백 결과(bool/tuple/dict/None)를 (ok, message) 로 정규화."""
    if result is None:
        return True, ""
    if isinstance(result, dict):
        ok = bool(result.get("ok", True))
        msg = str(result.get("message") or result.get("reason") or "")
        return ok, msg
    if isinstance(result, tuple):
        ok = bool(result[0]) if result else False
        msg = str(result[1]) if len(result) > 1 and result[1] else ""
        return ok, msg
    return bool(result), ""


class CueManager:
    """PVW 큐잉·스탠바이·A/B 슬롯 역할 교체 정책 관리자."""

    def __init__(self, event_bus=None, adapter=None):
        self.event_bus = event_bus if event_bus is not None else EventBus()
        self.adapter = adapter
        self.lock = threading.RLock()
        self.active = "A"          # 지금 PGM 역할을 맡은 슬롯
        self.pvw_index = -1        # PVW 에 세워 둔 항목 번호
        self.pvw_ready = False     # 첫 화면 준비 완료 → TAKE 가능
        self.pvw_pending = False   # 첫 화면 준비 중
        self.pvw_error = ""
        self._token = 0            # PVW 준비 작업 무효화 토큰
        self._counters = {
            "cue_requested": 0,
            "cue_ready": 0,
            "cue_stale": 0,
            "cue_failed": 0,
            "cue_rejected": 0,
            "take": 0,
            "take_rejected": 0,
            "cleared": 0,
        }

    # ---- 슬롯 -----------------------------------------------------------
    @property
    def pgm_slot(self):
        with self.lock:
            return self.active

    @property
    def pvw_slot(self):
        with self.lock:
            return "B" if self.active == "A" else "A"

    def other_slot(self):
        return self.pvw_slot

    def slots(self):
        """A/B 슬롯의 현재 역할 스냅샷."""
        with self.lock:
            pvw_slot = "B" if self.active == "A" else "A"
            return {
                "A": {"role": "pgm" if self.active == "A" else "pvw"},
                "B": {"role": "pgm" if self.active == "B" else "pvw"},
                "pgm_slot": self.active,
                "pvw_slot": pvw_slot,
                "pvw_index": self.pvw_index,
                "pvw_ready": bool(self.pvw_ready),
            }

    # ---- PVW 큐잉 -------------------------------------------------------
    def cue(self, index, *, generation=None, current_pgm=-1,
            pgm_playing=False, block_same_as_pgm=True, call_adapter=True):
        """PVW 에 ``index`` 항목을 세운다(재생은 하지 않음).

        반환값 dict: ``{ok, status, reason, index, token}``
        """
        with self.lock:
            if generation is not None and int(generation) != self._token:
                self._counters["cue_stale"] += 1
                return {"ok": False, "status": "stale", "reason": "stale_cue",
                        "index": self.pvw_index, "token": self._token}
            if index is None:
                self._counters["cue_rejected"] += 1
                return {"ok": False, "status": "rejected",
                        "reason": "no_index", "index": -1, "token": self._token}
            try:
                index = int(index)
            except (TypeError, ValueError):
                self._counters["cue_rejected"] += 1
                return {"ok": False, "status": "rejected",
                        "reason": "invalid_index", "index": -1,
                        "token": self._token}
            if block_same_as_pgm and index == current_pgm and pgm_playing:
                # PVW 는 PGM 과 같은 화면을 동시에 세울 수 없다 (PGM 불침범)
                self._counters["cue_rejected"] += 1
                return {"ok": False, "status": "rejected",
                        "reason": "same_as_pgm", "index": self.pvw_index,
                        "token": self._token}
            if self.pvw_index == index and self.pvw_ready:
                return {"ok": True, "status": "already_ready", "reason": "",
                        "index": index, "token": self._token}
            if self.pvw_index == index and self.pvw_pending:
                return {"ok": True, "status": "already_pending", "reason": "",
                        "index": index, "token": self._token}
            self._token += 1
            token = self._token
            self.pvw_index = index
            self.pvw_ready = False
            self.pvw_pending = True
            self.pvw_error = ""
            self._counters["cue_requested"] += 1
        if call_adapter and self.adapter is not None:
            fn = getattr(self.adapter, "cue", None)
            if callable(fn):
                try:
                    res = fn(index)
                except Exception as exc:
                    res = (False, f"cue_callback_error: {exc}")
                ok, msg = _as_result(res)
                if not ok:
                    self.fail(index, msg or "cue_failed", token=token)
                    return {"ok": False, "status": "failed",
                            "reason": msg or "cue_failed", "index": index,
                            "token": token}
        self._publish(EVENT_CUE_REQUESTED, "pending", index=index,
                      token=token)
        return {"ok": True, "status": "pending", "reason": "", "index": index,
                "token": token}

    def mark_ready(self, index, *, token=None, generation=None):
        """비동기 준비 완료 통지. 토큰이 다르면(낡은 결과) 폐기한다."""
        tok = token if token is not None else generation
        with self.lock:
            if tok is not None and int(tok) != self._token:
                self._counters["cue_stale"] += 1
                return {"ok": False, "status": "stale", "reason": "stale_cue",
                        "index": self.pvw_index, "token": self._token}
            if index is None or int(index) != self.pvw_index:
                self._counters["cue_stale"] += 1
                return {"ok": False, "status": "stale", "reason": "index_changed",
                        "index": self.pvw_index, "token": self._token}
            self.pvw_pending = False
            self.pvw_ready = True
            self.pvw_error = ""
            self._counters["cue_ready"] += 1
            self._publish(EVENT_CUE_READY, "ready", index=self.pvw_index,
                          token=self._token)
            return {"ok": True, "status": "ready", "reason": "",
                    "index": self.pvw_index, "token": self._token}

    def fail(self, index, reason="cue_failed", *, token=None):
        tok = token if token is not None else self._token
        with self.lock:
            if int(tok) != self._token:
                self._counters["cue_stale"] += 1
                return {"ok": False, "status": "stale", "reason": "stale_cue"}
            self.pvw_pending = False
            self.pvw_ready = False
            self.pvw_error = str(reason or "cue_failed")
            self._counters["cue_failed"] += 1
            self._publish(EVENT_CUE_FAILED, "failed", index=self.pvw_index,
                          token=self._token, reason=self.pvw_error)
            return {"ok": True, "status": "failed", "reason": self.pvw_error,
                    "index": self.pvw_index, "token": self._token}

    def clear(self, reason="cleared"):
        """PVW 대기를 비운다(준비 중인 작업도 토큰을 올려 무효화)."""
        with self.lock:
            old_index = self.pvw_index
            self._token += 1
            self.pvw_index = -1
            self.pvw_ready = False
            self.pvw_pending = False
            self.pvw_error = ""
            self._counters["cleared"] += 1
            self._publish(EVENT_CUE_CLEARED, "cleared", index=old_index,
                          token=self._token, reason=reason)
            return {"ok": True, "reason": reason, "token": self._token}

    # ---- TAKE -----------------------------------------------------------
    def take(self, *, generation=None, call_adapter=True):
        """PVW 에 준비된 항목을 PGM 으로 올린다(A/B 슬롯 역할 교체).

        준비(``pvw_ready``)가 안 됐거나 어댑터 실제 실행이 실패하면 슬롯을
        바꾸지 않는다(fail-closed). PGM/PVW 출력 소유권은 OutputOwnership 이
        따로 관리하며, 이 메서드는 소유권을 직접 건드리지 않는다.
        """
        with self.lock:
            if generation is not None and int(generation) != self._token:
                self._counters["take_rejected"] += 1
                return {"ok": False, "status": "rejected",
                        "reason": "stale_cue", "token": self._token}
            if not self.pvw_ready or not (0 <= self.pvw_index):
                self._counters["take_rejected"] += 1
                return {"ok": False, "status": "rejected",
                        "reason": "pvw_not_ready", "token": self._token}
            index = self.pvw_index
        if call_adapter and self.adapter is not None:
            fn = getattr(self.adapter, "take", None)
            if callable(fn):
                try:
                    res = fn(index)
                except Exception as exc:
                    res = (False, f"take_callback_error: {exc}")
                ok, msg = _as_result(res)
                if not ok:
                    with self.lock:
                        self._counters["take_rejected"] += 1
                    return {"ok": False, "status": "rejected",
                            "reason": msg or "take_failed", "index": index,
                            "token": self._token}
        with self.lock:
            if not self.pvw_ready or self.pvw_index != index:
                # 어댑터 실행 사이 상태가 바뀌었다 → 취소
                self._counters["take_rejected"] += 1
                return {"ok": False, "status": "rejected",
                        "reason": "cue_changed", "token": self._token}
            old_slot = self.active
            self.active = "B" if old_slot == "A" else "A"
            new_slot = self.active
            prev_index = self.pvw_index
            self.pvw_index = -1
            self.pvw_ready = False
            self.pvw_pending = False
            self.pvw_error = ""
            self._token += 1
            self._counters["take"] += 1
            result = {
                "ok": True, "status": "taken", "reason": "",
                "index": prev_index, "pgm_slot": new_slot,
                "previous_pgm_slot": old_slot, "pvw_slot": old_slot,
                "token": self._token,
            }
            self._publish(EVENT_TAKE_EXECUTED, "taken", index=prev_index,
                          token=self._token, pgm_slot=new_slot,
                          previous_pgm_slot=old_slot)
            return result

    # ---- 어댑터 상태 동기화(비침습) --------------------------------------
    def sync_from_status(self, pvw_index=None, pvw_ready=None,
                         pvw_pending=None, pvw_error=None):
        """기존 ProgramPlayer 상태를 논리 PVW 상태로 그대로 비춘다(토큰은 유지)."""
        with self.lock:
            if pvw_index is not None:
                try:
                    idx = int(pvw_index)
                except (TypeError, ValueError):
                    idx = -1
                if idx != self.pvw_index:
                    self.pvw_index = idx
                    if idx >= 0:
                        self._token += 1
            if pvw_ready is not None:
                self.pvw_ready = bool(pvw_ready)
            if pvw_pending is not None:
                self.pvw_pending = bool(pvw_pending)
            if pvw_error is not None:
                self.pvw_error = str(pvw_error or "")
            return self.snapshot()

    # ---- 스냅샷 ---------------------------------------------------------
    def snapshot(self):
        with self.lock:
            pvw_slot = "B" if self.active == "A" else "A"
            return {
                "active_slot": self.active,
                "pgm_slot": self.active,
                "pvw_slot": pvw_slot,
                "slots": self.slots(),
                "pvw_index": self.pvw_index,
                "pvw_ready": bool(self.pvw_ready),
                "pvw_pending": bool(self.pvw_pending),
                "pvw_error": self.pvw_error,
                "token": self._token,
                "generation": self._token,
                "counters": dict(self._counters),
                "timestamp": time.monotonic(),
            }

    # ---- 내부 -----------------------------------------------------------
    def _publish(self, event, state, **fields):
        if self.event_bus is None:
            return None
        fields.setdefault("item_id", "")
        return self.event_bus.publish(
            event, engine="playback", state=state,
            item_id=fields.pop("item_id"), index=fields.pop("index", -1),
            **fields)


__all__ = [
    "CueManager",
    "SLOTS",
    "EVENT_CUE_REQUESTED",
    "EVENT_CUE_READY",
    "EVENT_CUE_FAILED",
    "EVENT_CUE_CLEARED",
    "EVENT_TAKE_EXECUTED",
]
