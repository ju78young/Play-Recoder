"""DeckLink Adapter — SDI 하드웨어 출력 인터페이스 래퍼 (Phase 5).

:class:`~app.output.sdi_controller.SDIController` 가 실제 SDI 출력(DeckLink Duo 2 /
UltraStudio 4K Mini 등)을 다룰 때 쓰는 **얇은 어댑터**다.

- 실제 장치 출력은 주입한 ``runner(role, device, std) -> handle`` 이 만든다
  (예: DeckLink 출력 ffmpeg 프로세스 핸들). ``runner`` 가 없으면 실제 하드웨어가
  없는 것으로 보고 **fail-closed** ``HARDWARE_REQUIRED`` 로 시작을 거부한다.
- 공개 메서드(``start``·``stop``·``publish``·``confirm_output``·``recover``)는
  어떤 예외도 밖으로 던지지 않고 오류 상태·카운터로 남긴다(예외 격리).
- :class:`SimulatedDeckLinkAdapter` 는 소프트웨어 시험용 시뮬레이션이며
  ``hardware_verified=False`` 로 표시한다 — 실장비 검증이 아니다(HARDWARE_REQUIRED).
- :class:`NullDeckLinkAdapter` 는 아무것도 내보내지 않고 항상 ``HARDWARE_REQUIRED``
  로 거부한다(기본 조립·읽기 전용 상태 노출용).
"""
from __future__ import annotations

import threading
import time

from app.media.ffmpeg_backend import DEFAULT_STANDARD, PROGRAM_STANDARDS

from .device_manager import HARDWARE_REQUIRED, PHASE5_PHASE

HARDWARE_REQUIRED_OUTPUT_MESSAGE = (
    "HARDWARE_REQUIRED: 실제 DeckLink/UltraStudio SDI 출력 장치가 연결되지 않았습니다 "
    "(실장비 검증 필요)"
)


class _SimHandle:
    """시뮬레이션 출력 핸들 — 프레임 수만 세고 절대 밖으로 나가지 않는다."""

    def __init__(self, role, device, std, *, fail_start=False,
                 die_after_frames=None):
        self.role = role
        self.device = device
        self.std = dict(std or {})
        self.alive = not fail_start
        self._fail_start = bool(fail_start)
        self.die_after_frames = die_after_frames
        self.frames = 0
        self.bytes = 0
        self.last_error = ""

    def write(self, frame=None, audio=None):
        if not self.alive:
            raise RuntimeError("simulated_output_not_alive")
        if self._fail_start:
            raise RuntimeError("simulated_start_failure")
        if frame:
            self.frames += 1
            self.bytes += len(frame)
        if audio:
            self.bytes += len(audio)
        if self.die_after_frames is not None and self.frames >= self.die_after_frames:
            self.alive = False
        return True

    def stop(self):
        self.alive = False

    def terminate(self):
        self.alive = False

    def close(self):
        self.alive = False


def _handle_alive(handle):
    if handle is None:
        return False
    alive = getattr(handle, "alive", None)
    if callable(alive):
        try:
            return bool(alive())
        except Exception:
            return False
    if alive is not None:
        return bool(alive)
    poll = getattr(handle, "poll", None)
    if callable(poll):
        try:
            return poll() is None
        except Exception:
            return False
    return True


def _handle_stop(handle):
    for name in ("stop", "terminate", "kill", "close"):
        fn = getattr(handle, name, None)
        if callable(fn):
            try:
                fn()
                return True
            except Exception:
                continue
    return False


class DeckLinkAdapter:
    """SDI 출력 어댑터 — 장치별 출력(역할: pgm_out/pvw_out)을 시작·정지·확인한다."""

    name = "DeckLinkAdapter"
    simulated = False

    def __init__(self, event_bus=None, *, runner=None, std=None,
                 clock=time.monotonic, hardware_verified=False):
        self.event_bus = event_bus
        self._runner = runner if callable(runner) else None
        self.std = dict(std or PROGRAM_STANDARDS[DEFAULT_STANDARD])
        self.clock = clock
        self._hardware_verified = bool(hardware_verified)
        self._lock = threading.RLock()
        self._outputs = {}
        self._last_error = ""
        self._counters = {
            "start": 0,
            "start_failed": 0,
            "stop": 0,
            "restarts": 0,
            "frames": 0,
            "bytes": 0,
            "errors": 0,
            "hardware_required_blocks": 0,
            "confirm_ok": 0,
            "confirm_failed": 0,
        }

    # ---- 가용성 ---------------------------------------------------------
    def available(self):
        return self._runner is not None

    def hardware_required_now(self):
        return not self.available()

    # ---- 내부 -----------------------------------------------------------
    def _spawn_locked(self, role, device, std, owner=""):
        if not self.available():
            self._counters["hardware_required_blocks"] += 1
            self._last_error = HARDWARE_REQUIRED_OUTPUT_MESSAGE
            return None, "HARDWARE_REQUIRED: SDI 출력 어댑터(runner)가 연결되지 않았습니다"
        try:
            handle = self._runner(role, device, dict(std or self.std))
        except Exception as exc:
            self._counters["errors"] += 1
            self._last_error = f"output_adapter_error: {exc}"
            return None, self._last_error
        if handle is None:
            self._counters["errors"] += 1
            self._last_error = "output_adapter_error: runner returned None"
            return None, self._last_error
        if not _handle_alive(handle):
            self._counters["errors"] += 1
            self._last_error = "output_adapter_not_alive"
            return None, self._last_error
        return handle, ""

    # ---- 제어 -----------------------------------------------------------
    def start(self, role="pgm_out", device="", std=None, owner=""):
        role = str(role or "pgm_out")
        device = str(device or "").strip()
        with self._lock:
            if not device or device == "none":
                self._counters["start_failed"] += 1
                self._last_error = "output_device_missing"
                return False, "output_device_missing"
            current = self._outputs.get(role)
            if current is not None and _handle_alive(current.get("handle")):
                if current.get("device") == device:
                    return True, "already_running"
                self._stop_locked(role, reason="replace")
            handle, reason = self._spawn_locked(role, device,
                                                std if std is not None else self.std,
                                                owner=owner)
            if handle is None:
                self._counters["start_failed"] += 1
                return False, reason
            self._outputs[role] = {
                "role": role,
                "device": device,
                "owner": str(owner or ""),
                "handle": handle,
                "started_at": self.clock(),
                "frames": 0,
                "bytes": 0,
                "error": "",
            }
            self._counters["start"] += 1
            self._last_error = ""
            return True, ""

    def stop(self, role=None, reason="stop"):
        with self._lock:
            if role is None:
                roles = list(self._outputs.keys())
                all_ok = True
                for r in roles:
                    res = self._stop_locked(r, reason=reason)
                    all_ok = bool(res[0]) and all_ok
                return all_ok, ""
            return self._stop_locked(str(role), reason=reason)

    def _stop_locked(self, role, reason="stop"):
        rec = self._outputs.pop(role, None)
        if rec is None:
            return True, ""
        _handle_stop(rec.get("handle"))
        rec["handle"] = None
        self._counters["stop"] += 1
        return True, ""

    def recover(self, role="pgm_out"):
        """끊긴 출력을 같은 장치·같은 소유자 기록으로 다시 시작한다."""
        role = str(role or "pgm_out")
        with self._lock:
            rec = self._outputs.get(role)
            if rec is None:
                return False, "output_not_started"
            device = rec.get("device")
            owner = rec.get("owner", "")
            _handle_stop(rec.get("handle"))
            handle, reason = self._spawn_locked(role, device, self.std, owner=owner)
            if handle is None:
                rec["handle"] = None
                rec["error"] = reason
                return False, reason
            rec["handle"] = handle
            rec["error"] = ""
            rec["started_at"] = self.clock()
            self._counters["restarts"] += 1
            self._counters["start"] += 1
            return True, ""

    # ---- 송출 -----------------------------------------------------------
    def publish(self, role="pgm_out", frame=None, audio=None):
        role = str(role or "pgm_out")
        with self._lock:
            rec = self._outputs.get(role)
            if rec is None:
                return False, "output_not_started"
            handle = rec.get("handle")
            if not _handle_alive(handle):
                rec["error"] = "output_not_alive"
                return False, "output_not_alive"
            try:
                writer = getattr(handle, "write", None)
                if callable(writer):
                    writer(frame, audio)
                size = len(frame) if frame else 0
                asize = len(audio) if audio else 0
                rec["frames"] += 1
                rec["bytes"] += size + asize
                self._counters["frames"] += 1
                self._counters["bytes"] += size + asize
            except Exception as exc:      # 쓰기 예외 격리
                rec["error"] = f"output_write_error: {exc}"
                self._last_error = rec["error"]
                self._counters["errors"] += 1
                return False, rec["error"]
            return True, ""

    # ---- 확인 -----------------------------------------------------------
    def confirm_output(self, role="pgm_out"):
        role = str(role or "pgm_out")
        with self._lock:
            rec = self._outputs.get(role)
            if rec is None:
                self._counters["confirm_failed"] += 1
                return False, "output_not_started"
            if not _handle_alive(rec.get("handle")):
                self._counters["confirm_failed"] += 1
                return False, "output_not_alive"
            self._counters["confirm_ok"] += 1
            return True, ""

    def confirm_stopped(self, role=None):
        with self._lock:
            if role is None:
                for rec in self._outputs.values():
                    if _handle_alive(rec.get("handle")):
                        return False, "output_still_alive"
                return True, ""
            rec = self._outputs.get(str(role))
            if rec is not None and _handle_alive(rec.get("handle")):
                return False, "output_still_alive"
            return True, ""

    def snapshot(self):
        with self._lock:
            outputs = {}
            for role, rec in self._outputs.items():
                handle = rec.get("handle")
                outputs[role] = {
                    "role": role,
                    "device": rec.get("device", ""),
                    "owner": rec.get("owner", ""),
                    "alive": bool(_handle_alive(handle)),
                    "started_at": rec.get("started_at"),
                    "frames": rec.get("frames", 0),
                    "bytes": rec.get("bytes", 0),
                    "error": rec.get("error", ""),
                }
            available = self.available()
            return {
                "phase": PHASE5_PHASE,
                "name": self.name,
                "simulated": bool(self.simulated),
                "available": bool(available),
                "hardware_required": (not available) and not self.simulated,
                "hardware_verified": bool(self._hardware_verified),
                "hardware_note": HARDWARE_REQUIRED_OUTPUT_MESSAGE,
                "outputs": outputs,
                "active_roles": [r for r, o in outputs.items() if o.get("alive")],
                "counters": dict(self._counters),
                "last_error": self._last_error,
                "clock": "time.monotonic",
            }


class SimulatedDeckLinkAdapter(DeckLinkAdapter):
    """시뮬레이션 SDI 어댑터 — 시험 전용, 실장비 검증 아님(``hardware_verified=False``)."""

    name = "SimulatedDeckLinkAdapter"
    simulated = True

    def __init__(self, event_bus=None, *, std=None, clock=time.monotonic,
                 fail_start=False, die_after_frames=None):
        self._sim_fail_start = bool(fail_start)
        self._sim_die_after_frames = die_after_frames
        super().__init__(event_bus=event_bus, runner=self._sim_runner, std=std,
                         clock=clock, hardware_verified=False)

    def _sim_runner(self, role, device, std):
        handle = _SimHandle(role, device, std,
                            fail_start=self._sim_fail_start,
                            die_after_frames=self._sim_die_after_frames)
        return handle if handle.alive else None


class NullDeckLinkAdapter(DeckLinkAdapter):
    """아무것도 내보내지 않는 어댑터 — 항상 fail-closed ``HARDWARE_REQUIRED``."""

    name = "NullDeckLinkAdapter"

    def __init__(self, event_bus=None, *, std=None, clock=time.monotonic):
        super().__init__(event_bus=event_bus, runner=None, std=std, clock=clock,
                         hardware_verified=False)

    def start(self, role="pgm_out", device="", std=None, owner=""):
        with self._lock:
            self._counters["start_failed"] += 1
            self._counters["hardware_required_blocks"] += 1
            self._last_error = HARDWARE_REQUIRED_OUTPUT_MESSAGE
            return False, ("HARDWARE_REQUIRED: SDI 출력 어댑터가 연결되지 "
                           "않았습니다 (NullDeckLinkAdapter)")

    def available(self):
        return False


__all__ = [
    "DeckLinkAdapter",
    "SimulatedDeckLinkAdapter",
    "NullDeckLinkAdapter",
    "HARDWARE_REQUIRED_OUTPUT_MESSAGE",
    "HARDWARE_REQUIRED",
]
