"""SDI Controller (Output Controller) — PGM/PVW SDI 출력 단일 통제자 (Phase 5).

Broadcast OS 의 7단계 단방향 흐름에서 **SDI 로 나가는 유일한 주체**다::

    StateManager → PlayoutEngine → MediaPipeline.confirm_output()
                                    → OutputController(SDIController).confirm_output()
                                        → SDI (DeckLinkAdapter)

- ``start_pgm``: ``OutputOwnership`` 의 ``pgm_video``·``pgm_audio`` 소유자 1명과
  이 컨트롤러의 활성 PGM 출력 싱크를 **1:1** 로 묶는다. 소유자가 없거나 둘이
  다르거나 다른 소유자면 fail-closed 로 거부한다.
- ``confirm_output``: 소유권이 그대로인지 + 어댑터가 살아 있는지 확인한다.
  하나라도 어긋나면 ``(False, reason)`` → ``ON_AIR`` 전이가 차단된다.
- ``stop_pgm`` / ``confirm_stopped``: 출력 정지와 확인.
- ``start_pvw`` / ``stop_pvw`` / ``confirm_pvw``: PVW 는 독립 채널이며 PGM 소유권·
  상태를 바꾸지 않는다. 물리 PVW 출력이 없으면 화면 PVW(``screen_preview``)로 동작한다.
- ``recover``: 장치가 끊겼을 때 **같은 소유자·같은 장치**로만 다시 시작한다.
  소유권이나 다른 엔진 상태를 임의로 바꾸지 않는다(불변 규칙 8).

장치가 없으면(:class:`NullDeckLinkAdapter`) 항상 ``HARDWARE_REQUIRED`` 로 거부한다.
시뮬레이션 어댑터 시험은 실장비 검증이 아니다(HARDWARE_REQUIRED).
"""
from __future__ import annotations

import threading
import time

from app.core.output_ownership import OutputOwnership
from app.media.ffmpeg_backend import DEFAULT_STANDARD, PROGRAM_STANDARDS

from .decklink_adapter import (
    DeckLinkAdapter,
    HARDWARE_REQUIRED_OUTPUT_MESSAGE,
    NullDeckLinkAdapter,
)
from .device_manager import DeviceManager, PHASE5_PHASE
from .passthrough import Passthrough

EVENT_OUTPUT_SDI_STARTED = "OUTPUT_SDI_STARTED"
EVENT_OUTPUT_SDI_STOPPED = "OUTPUT_SDI_STOPPED"
EVENT_OUTPUT_SDI_RECOVERY = "OUTPUT_SDI_RECOVERY"
EVENT_OUTPUT_SDI_FAILED = "OUTPUT_SDI_FAILED"

_PGM_CHANNELS = ("pgm_video", "pgm_audio")
_PVW_CHANNELS = ("pvw_video", "pvw_audio")


def _tuple(res, default_reason="output_failed"):
    if res is None:
        return True, ""
    if isinstance(res, dict):
        return bool(res.get("ok", False)), str(res.get("reason") or res.get("message") or "")
    if isinstance(res, tuple):
        ok = bool(res[0]) if res else False
        reason = str(res[1]) if len(res) > 1 and res[1] else ""
        return ok, (reason or ("" if ok else default_reason))
    return bool(res), ("" if res else default_reason)


class SDIController:
    """PGM/PVW SDI 출력 컨트롤러 — OutputOwnership 1:1 연결·확인·복구."""

    name = "SDIController"

    def __init__(self, event_bus=None, *, output_ownership=None,
                 device_manager=None, adapter=None, passthrough=None,
                 std=None, owner="playout", pvw_owner="preview",
                 clock=time.monotonic, hardware_available=None):
        self.event_bus = event_bus
        self.output_ownership = (output_ownership if output_ownership is not None
                                 else OutputOwnership(event_bus=event_bus))
        if event_bus is None and self.output_ownership.event_bus is not None:
            self.event_bus = self.output_ownership.event_bus
        self.device_manager = (device_manager if device_manager is not None
                               else DeviceManager(event_bus=event_bus))
        self.adapter = (adapter if adapter is not None
                        else NullDeckLinkAdapter(event_bus=event_bus))
        self.passthrough = (passthrough if passthrough is not None
                            else Passthrough(event_bus=event_bus))
        self.std = dict(std or PROGRAM_STANDARDS[DEFAULT_STANDARD])
        self.owner = str(owner or "playout")
        self.pvw_owner = str(pvw_owner or "preview")
        self.clock = clock
        self._hardware_available = hardware_available
        self._lock = threading.RLock()
        self._pgm = None
        self._pvw = None
        self._last_error = ""
        self._last_confirm = {"ok": False, "reason": "", "at": None, "stage": ""}
        self._last_recovery = None
        self._counters = {
            "start": 0,
            "start_failed": 0,
            "already_started": 0,
            "stop": 0,
            "recovery": 0,
            "recovery_failed": 0,
            "confirm_ok": 0,
            "confirm_failed": 0,
            "hardware_required_blocks": 0,
            "pvw_start": 0,
            "pvw_stop": 0,
            "ownership_mismatch": 0,
        }

    # ---- 소유권 1:1 확인 --------------------------------------------------
    def _ownership_pgm(self, expected=None, owners=None):
        """PGM 영상·오디오 소유자가 한 사람이고 expected 와 같은지 확인한다."""
        if owners is None:
            owners = self.output_ownership.owners()
        v = owners.get("pgm_video")
        a = owners.get("pgm_audio")
        if v is None or a is None:
            return False, "pgm_ownership_missing"
        cv = str(v.get("consumer_id") or "")
        ca = str(a.get("consumer_id") or "")
        if not cv or cv != ca:
            return False, "pgm_owner_mismatch"
        if expected is not None and cv != str(expected):
            return False, "pgm_owner_mismatch"
        for rec in (v, a):
            st = rec.get("state")
            if st is not None and st != "active":
                return False, "pgm_ownership_not_active"
        return True, ""

    def _ownership_pvw(self, expected=None, owners=None):
        if owners is None:
            owners = self.output_ownership.owners()
        v = owners.get("pvw_video")
        a = owners.get("pvw_audio")
        if v is None and a is None:
            return False, "pvw_ownership_missing"
        if v is None or a is None:
            return False, "pvw_ownership_mismatch"
        cv = str(v.get("consumer_id") or "")
        ca = str(a.get("consumer_id") or "")
        if not cv or cv != ca:
            return False, "pvw_owner_mismatch"
        if expected is not None and cv != str(expected):
            return False, "pvw_owner_mismatch"
        return True, ""

    def sync_with_ownership(self):
        """소유권과 컨트롤러의 활성 PGM 싱크가 1:1 로 맞는지 (읽기 전용)."""
        with self._lock:
            owners = self.output_ownership.owners()
            if self._pgm is None:
                return {"paired": False, "reason": "output_not_started",
                        "consumer_id": None, "owners": owners}
            ok, reason = self._ownership_pgm(expected=self._pgm["consumer_id"],
                                             owners=owners)
            return {"paired": bool(ok), "reason": reason,
                    "consumer_id": self._pgm["consumer_id"], "owners": owners}

    # ---- 가용성 ---------------------------------------------------------
    def hardware_required_now(self):
        if self._hardware_available is not None:
            try:
                return not bool(self._hardware_available())
            except Exception:
                return True
        if bool(getattr(self.adapter, "simulated", False)):
            return False
        try:
            return not bool(self.adapter.available())
        except Exception:
            return True

    # ---- PGM 시작·정지·확인 ------------------------------------------------
    def start_pgm(self, *, item_id="", generation=None, request_id="",
                  owner=None, device=None):
        """PGM SDI 출력을 시작한다. OutputOwnership 소유자와 1:1 로 묶는다."""
        owner = str(owner or self.owner)
        with self._lock:
            cur = self._pgm
            if cur is not None:
                if cur["consumer_id"] != owner:
                    self._counters["ownership_mismatch"] += 1
                    return False, "existing_owner_not_released"
                try:
                    alive, _ = _tuple(self.adapter.confirm_output("pgm_out"))
                except Exception:
                    alive = False
                if alive:
                    self._counters["already_started"] += 1
                    return True, "already_started"
                # 어댑터만 죽었다 — 같은 소유자·같은 장치로 다시 시작
                self.adapter.stop("pgm_out", reason="restart")

            ok, reason = self._ownership_pgm(expected=owner)
            if not ok:
                self._counters["start_failed"] += 1
                if reason == "pgm_owner_mismatch":
                    self._counters["ownership_mismatch"] += 1
                self._last_error = reason
                return False, reason

            dev = str(device or "").strip()
            if not dev:
                dev = str(self.device_manager.role_device("pgm_out") or "").strip()
            if not dev:
                if bool(getattr(self.adapter, "simulated", False)):
                    dev = "SIM-PGM"
                else:
                    self._counters["start_failed"] += 1
                    self._counters["hardware_required_blocks"] += 1
                    self._last_error = HARDWARE_REQUIRED_OUTPUT_MESSAGE
                    self._publish(EVENT_OUTPUT_SDI_FAILED, "blocked",
                                  {"owner": owner, "reason": "HARDWARE_REQUIRED",
                                   "item_id": str(item_id or "")})
                    return False, HARDWARE_REQUIRED_OUTPUT_MESSAGE

            if bool(getattr(self.adapter, "simulated", False)) is False:
                # 실제 어댑터: 장치 배정이 실장비 가용 상태인지 한 번 더 확인
                hw_ok, hw_reason = self.device_manager.require_hardware("pgm_out")
                if not hw_ok:
                    self._counters["start_failed"] += 1
                    self._counters["hardware_required_blocks"] += 1
                    self._last_error = hw_reason or HARDWARE_REQUIRED_OUTPUT_MESSAGE
                    self._publish(EVENT_OUTPUT_SDI_FAILED, "blocked",
                                  {"owner": owner, "reason": "HARDWARE_REQUIRED",
                                   "item_id": str(item_id or "")})
                    return False, self._last_error

            try:
                res = self.adapter.start("pgm_out", dev, std=self.std, owner=owner)
                started, reason = _tuple(res, "output_start_failed")
            except Exception as exc:       # 어댑터 예외 격리
                started, reason = False, f"output_adapter_error: {exc}"
            if not started:
                self._counters["start_failed"] += 1
                if "hardware" in str(reason).lower():
                    self._counters["hardware_required_blocks"] += 1
                self._last_error = reason or "output_start_failed"
                self._publish(EVENT_OUTPUT_SDI_FAILED, "failed",
                              {"owner": owner, "reason": self._last_error,
                               "item_id": str(item_id or "")})
                return False, self._last_error

            self._pgm = {
                "consumer_id": owner,
                "item_id": str(item_id or ""),
                "device": dev,
                "generation": generation,
                "request_id": str(request_id or ""),
                "started_at": self.clock(),
                "recovered_at": None,
            }
            self._counters["start"] += 1
            self._last_error = ""
            self._publish(EVENT_OUTPUT_SDI_STARTED, "on_air",
                          {"owner": owner, "consumer_id": owner,
                           "device": dev, "item_id": str(item_id or ""),
                           "generation": generation,
                           "request_id": str(request_id or "")})
            return True, ""

    def stop_pgm(self, *, reason="stop", owner=None):
        with self._lock:
            cur = self._pgm
            if cur is None:
                try:
                    self.adapter.stop("pgm_out", reason=reason)
                except Exception:
                    pass
                return True, "already_stopped"
            if owner is not None and str(owner) != cur["consumer_id"]:
                return False, "not_owner"
            try:
                self.adapter.stop("pgm_out", reason=reason)
            except Exception as exc:
                self._last_error = f"output_stop_error: {exc}"
            self._pgm = None
            self._counters["stop"] += 1
            self._publish(EVENT_OUTPUT_SDI_STOPPED, "stopped",
                          {"owner": cur["consumer_id"],
                           "consumer_id": cur["consumer_id"],
                           "device": cur.get("device", ""),
                           "item_id": cur.get("item_id", ""),
                           "reason": str(reason or "")})
            return True, ""

    def confirm_output(self, context=None):
        """PGM SDI 출력 확인 — 소유권 1:1 유지 + 어댑터 생존."""
        with self._lock:
            cur = self._pgm
            if cur is None:
                return self._confirm_result(False, "output_not_started", "pgm")
            ok, reason = self._ownership_pgm(expected=cur["consumer_id"])
            if not ok:
                self._counters["ownership_mismatch"] += 1
                return self._confirm_result(False, f"output_{reason}", "pgm")
            try:
                alive, areason = _tuple(self.adapter.confirm_output("pgm_out"),
                                        "output_not_alive")
            except Exception as exc:
                alive, areason = False, f"output_confirm_error: {exc}"
            if not alive:
                return self._confirm_result(False, areason or "output_not_alive", "pgm")
            return self._confirm_result(True, "", "pgm")

    def confirm_stopped(self):
        with self._lock:
            if self._pgm is not None:
                return False, "output_still_active"
            try:
                stopped, reason = _tuple(self.adapter.confirm_stopped("pgm_out"),
                                         "output_still_alive")
            except Exception as exc:
                return False, f"output_confirm_error: {exc}"
            if not stopped:
                return False, reason or "output_still_alive"
            return True, ""

    def _confirm_result(self, ok, reason, stage):
        self._last_confirm = {"ok": bool(ok), "reason": str(reason or ""),
                              "at": self.clock(), "stage": str(stage or "")}
        if ok:
            self._counters["confirm_ok"] += 1
            return True, ""
        self._counters["confirm_failed"] += 1
        return False, (reason or "output_unconfirmed")

    # ---- PVW (독립 채널) --------------------------------------------------
    def start_pvw(self, *, item_id="", mode=None, owner=None, device=None):
        """PVW 출력 시작 — PGM 소유권·상태를 바꾸지 않는다."""
        owner = str(owner or self.pvw_owner)
        with self._lock:
            cur = self._pvw
            if cur is not None:
                if cur["consumer_id"] != owner:
                    return False, "existing_owner_not_released"
                if cur["mode"] == "screen_preview":
                    return True, "already_started"
                try:
                    alive, _ = _tuple(self.adapter.confirm_output("pvw_out"))
                except Exception:
                    alive = False
                if alive:
                    return True, "already_started"
                self.adapter.stop("pvw_out", reason="restart")

            requested = str(mode or "auto").lower()
            dev = str(device or "").strip()
            if not dev:
                dev = str(self.device_manager.role_device("pvw_out") or "").strip()
            chosen_mode = "screen_preview" if requested in ("auto", "screen_preview") else "sdi"
            if requested == "sdi" and not dev:
                if bool(getattr(self.adapter, "simulated", False)):
                    dev = "SIM-PVW"
                else:
                    self._counters["hardware_required_blocks"] += 1
                    return False, HARDWARE_REQUIRED_OUTPUT_MESSAGE
            if requested in ("auto", "screen_preview"):
                # 물리 PVW 장치가 없으면 화면 PVW (기존 앱 동작과 같음)
                if not dev or (not bool(getattr(self.adapter, "simulated", False))
                               and not bool(self.adapter.available())):
                    chosen_mode = "screen_preview"
                else:
                    chosen_mode = "sdi"
            if chosen_mode == "sdi":
                try:
                    res = self.adapter.start("pvw_out", dev, std=self.std,
                                             owner=owner)
                    started, reason = _tuple(res, "pvw_start_failed")
                except Exception as exc:
                    started, reason = False, f"output_adapter_error: {exc}"
                if not started:
                    self._last_error = reason or "pvw_start_failed"
                    return False, self._last_error

            # PVW 소유권(pvw_video/pvw_audio)만 획득 — PGM 채널은 절대 건드리지 않는다
            for ch in _PVW_CHANNELS:
                res = self.output_ownership.acquire(
                    ch, owner, engine="preview_engine",
                    item_id=str(item_id or ""))
                if not res.get("ok") and res.get("reason") != "already_owner":
                    if chosen_mode == "sdi":
                        self.adapter.stop("pvw_out", reason="pvw_ownership_failed")
                    self._last_error = str(res.get("reason") or "pvw_ownership_failed")
                    return False, self._last_error

            self._pvw = {
                "consumer_id": owner,
                "item_id": str(item_id or ""),
                "device": dev if chosen_mode == "sdi" else "",
                "mode": chosen_mode,
                "started_at": self.clock(),
            }
            self._counters["pvw_start"] += 1
            return True, ""

    def stop_pvw(self, *, owner=None, reason="stop"):
        with self._lock:
            cur = self._pvw
            if cur is None:
                return True, "already_stopped"
            if owner is not None and str(owner) != cur["consumer_id"]:
                return False, "not_owner"
            if cur.get("mode") == "sdi":
                try:
                    self.adapter.stop("pvw_out", reason=reason)
                except Exception:
                    pass
            for ch in _PVW_CHANNELS:
                self.output_ownership.release(ch, cur["consumer_id"], reason=reason)
            self._pvw = None
            self._counters["pvw_stop"] += 1
            return True, ""

    def confirm_pvw(self):
        with self._lock:
            cur = self._pvw
            if cur is None:
                return False, "pvw_not_started"
            if cur.get("mode") == "screen_preview":
                return True, ""
            try:
                alive, reason = _tuple(self.adapter.confirm_output("pvw_out"),
                                       "pvw_not_alive")
            except Exception as exc:
                return False, f"output_confirm_error: {exc}"
            return (True, "") if alive else (False, reason or "pvw_not_alive")

    # ---- 복구 -----------------------------------------------------------
    def recover(self, reason="recovery"):
        """끊긴 PGM 출력을 같은 소유자·같은 장치로 다시 시작한다."""
        with self._lock:
            cur = self._pgm
            if cur is None:
                return False, "no_active_output"
            ok, oreason = self._ownership_pgm(expected=cur["consumer_id"])
            if not ok:
                # 소유권이 사라졌는데 임의로 다시 잡지 않는다(fail-closed)
                self._counters["ownership_mismatch"] += 1
                self._record_recovery(False, f"output_{oreason}", reason)
                return False, f"output_{oreason}"
            try:
                rec_ok, rreason = _tuple(self.adapter.recover("pgm_out"),
                                         "output_recovery_failed")
            except Exception as exc:
                rec_ok, rreason = False, f"output_recovery_error: {exc}"
            if not rec_ok:
                self._counters["recovery_failed"] += 1
                self._last_error = rreason or "output_recovery_failed"
                self._record_recovery(False, self._last_error, reason)
                self._publish(EVENT_OUTPUT_SDI_FAILED, "recovery_failed",
                              {"owner": cur["consumer_id"],
                               "reason": self._last_error, "trigger": str(reason)})
                return False, self._last_error
            cur["recovered_at"] = self.clock()
            self._counters["recovery"] += 1
            self._last_error = ""
            self._record_recovery(True, "", reason)
            self._publish(EVENT_OUTPUT_SDI_RECOVERY, "recovered",
                          {"owner": cur["consumer_id"],
                           "consumer_id": cur["consumer_id"],
                           "device": cur.get("device", ""),
                           "trigger": str(reason)})
            return True, ""

    def recover_if_needed(self):
        with self._lock:
            cur = self._pgm
            if cur is None:
                return False, "no_active_output"
            try:
                alive, _ = _tuple(self.adapter.confirm_output("pgm_out"))
            except Exception:
                alive = False
            if alive:
                return True, "healthy"
            return self.recover(reason="health_check")

    def _record_recovery(self, ok, reason, trigger):
        self._last_recovery = {
            "ok": bool(ok), "reason": str(reason or ""),
            "trigger": str(trigger or ""), "at": self.clock(),
        }

    # ---- 이벤트·스냅샷 ----------------------------------------------------
    def _publish(self, event, state, fields=None):
        if self.event_bus is None:
            return None
        data = dict(fields or {})
        item_id = str(data.pop("item_id", "") or "")
        return self.event_bus.publish(
            event, engine="output", state=state, item_id=item_id, **data)

    def snapshot(self):
        with self._lock:
            adapter_snap = {}
            try:
                fn = getattr(self.adapter, "snapshot", None)
                if callable(fn):
                    adapter_snap = dict(fn() or {})
            except Exception as exc:
                adapter_snap = {"error": str(exc)}
            passthrough_snap = None
            try:
                pfn = getattr(self.passthrough, "snapshot", None)
                if callable(pfn):
                    passthrough_snap = pfn()
            except Exception as exc:
                passthrough_snap = {"error": str(exc)}
            owners = self.output_ownership.owners()
            pairing_ok, pairing_reason = (
                self._ownership_pgm(expected=self._pgm["consumer_id"], owners=owners)
                if self._pgm is not None else (False, "output_not_started"))
            adapter_outputs = adapter_snap.get("outputs", {})
            pgm = None
            if self._pgm is not None:
                pgm = dict(self._pgm)
                pgm["adapter_alive"] = bool(
                    adapter_outputs.get("pgm_out", {}).get("alive", False))
                pgm["paired"] = bool(pairing_ok)
            pvw = dict(self._pvw) if self._pvw is not None else None
            if pvw is not None:
                pvw["adapter_alive"] = bool(
                    adapter_outputs.get("pvw_out", {}).get("alive", False))
            simulated = bool(getattr(self.adapter, "simulated", False))
            adapter_available = bool(adapter_snap.get("available", False))
            hardware_required = self.hardware_required_now()
            return {
                "phase": PHASE5_PHASE,
                "name": self.name,
                "owner": self.owner,
                "pvw_owner": self.pvw_owner,
                "active": self._pgm is not None,
                "pgm": pgm,
                "pvw": pvw,
                "pairing": {
                    "owner": self._pgm["consumer_id"] if self._pgm else None,
                    "paired": bool(pairing_ok),
                    "reason": pairing_reason,
                },
                "adapter": adapter_snap,
                "passthrough": passthrough_snap,
                "devices": {
                    "available": False if hardware_required else True,
                    "hardware_required": bool(hardware_required),
                    "assignment": self.device_manager.ensure_assignment(),
                },
                "simulated": simulated,
                "available": bool(adapter_available or simulated),
                "hardware_required": bool(hardware_required),
                "hardware_verified": bool(adapter_snap.get("hardware_verified", False)),
                "hardware_note": HARDWARE_REQUIRED_OUTPUT_MESSAGE,
                "error": self._last_error,
                "last_confirm": dict(self._last_confirm),
                "last_recovery": (dict(self._last_recovery)
                                  if self._last_recovery else None),
                "counters": dict(self._counters),
                "clock": "time.monotonic",
            }


# 문서·시험에서 OutputController 라는 이름으로도 부른다
OutputController = SDIController

__all__ = [
    "SDIController",
    "OutputController",
    "EVENT_OUTPUT_SDI_STARTED",
    "EVENT_OUTPUT_SDI_STOPPED",
    "EVENT_OUTPUT_SDI_RECOVERY",
    "EVENT_OUTPUT_SDI_FAILED",
    "DeckLinkAdapter",
]
