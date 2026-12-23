"""Passthrough — 입력 SDI 패스스루 어댑터 인터페이스 (Phase 5).

2번(또는 ``rec_in``) 입력으로 들어온 SDI 신호를 재생 엔진을 거치지 않고
``passthrough_out`` 출력으로 그대로 내보내는 경로다. PGM 출력 소유권과
독립적이며, 시작·정지·예외 격리 규칙은 :class:`~app.output.decklink_adapter.DeckLinkAdapter`
와 같다.

- ``runner(input_device, output_device, std) -> handle`` 이 실제 패스스루 프로세스를
  만든다. 없으면 fail-closed ``HARDWARE_REQUIRED``.
- :class:`SimulatedPassthrough` 는 소프트웨어 시험용 시뮬레이션이다
  (``hardware_verified=False``).
"""
from __future__ import annotations

import threading
import time

from app.media.ffmpeg_backend import DEFAULT_STANDARD, PROGRAM_STANDARDS

from .device_manager import PHASE5_PHASE

PASSTHROUGH_HARDWARE_MESSAGE = (
    "HARDWARE_REQUIRED: 실제 SDI 패스스루 입력·출력 장치는 실장비에서 확인해야 합니다"
)


class _PassHandle:
    def __init__(self, input_device, output_device, std, *, fail_start=False):
        self.input_device = input_device
        self.output_device = output_device
        self.std = dict(std or {})
        self.alive = not fail_start
        self.frames = 0
        self.bytes = 0

    def write(self, data):
        if not self.alive:
            raise RuntimeError("passthrough_not_alive")
        if data:
            self.frames += 1
            self.bytes += len(data)
        return True

    def stop(self):
        self.alive = False

    def terminate(self):
        self.alive = False

    def close(self):
        self.alive = False


def _alive(handle):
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


def _stop(handle):
    for name in ("stop", "terminate", "kill", "close"):
        fn = getattr(handle, name, None)
        if callable(fn):
            try:
                fn()
                return True
            except Exception:
                continue
    return False


class Passthrough:
    """입력 SDI → 출력 SDI 패스스루 어댑터 (PGM 소유권과 분리)."""

    name = "Passthrough"
    simulated = False

    def __init__(self, event_bus=None, *, runner=None, std=None,
                 clock=time.monotonic, hardware_verified=False):
        self.event_bus = event_bus
        self._runner = runner if callable(runner) else None
        self.std = dict(std or PROGRAM_STANDARDS[DEFAULT_STANDARD])
        self.clock = clock
        self._hardware_verified = bool(hardware_verified)
        self._lock = threading.RLock()
        self._active = None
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

    def available(self):
        return self._runner is not None

    def _spawn_locked(self, input_device, output_device, std):
        if not self.available():
            self._counters["hardware_required_blocks"] += 1
            self._last_error = PASSTHROUGH_HARDWARE_MESSAGE
            return None, ("HARDWARE_REQUIRED: 패스스루 어댑터(runner)가 연결되지 "
                          "않았습니다")
        try:
            handle = self._runner(input_device, output_device, dict(std or self.std))
        except Exception as exc:
            self._counters["errors"] += 1
            self._last_error = f"passthrough_adapter_error: {exc}"
            return None, self._last_error
        if handle is None or not _alive(handle):
            self._counters["errors"] += 1
            self._last_error = "passthrough_adapter_not_alive"
            return None, self._last_error
        return handle, ""

    def start(self, input_device="", output_device="", std=None):
        input_device = str(input_device or "").strip()
        output_device = str(output_device or "").strip()
        with self._lock:
            if not input_device or not output_device:
                self._counters["start_failed"] += 1
                self._last_error = "passthrough_device_missing"
                return False, "passthrough_device_missing"
            cur = self._active
            if cur is not None and _alive(cur.get("handle")):
                if (cur.get("input_device") == input_device
                        and cur.get("output_device") == output_device):
                    return True, "already_running"
                self._stop_locked(reason="replace")
            handle, reason = self._spawn_locked(input_device, output_device,
                                                std if std is not None else self.std)
            if handle is None:
                self._counters["start_failed"] += 1
                return False, reason
            self._active = {
                "input_device": input_device,
                "output_device": output_device,
                "handle": handle,
                "started_at": self.clock(),
                "frames": 0,
                "bytes": 0,
                "error": "",
            }
            self._counters["start"] += 1
            self._last_error = ""
            return True, ""

    def _stop_locked(self, reason="stop"):
        rec, self._active = self._active, None
        if rec is not None:
            _stop(rec.get("handle"))
            self._counters["stop"] += 1
        return True, ""

    def stop(self, reason="stop"):
        with self._lock:
            return self._stop_locked(reason=reason)

    def publish(self, data=None):
        with self._lock:
            rec = self._active
            if rec is None:
                return False, "passthrough_not_started"
            if not _alive(rec.get("handle")):
                rec["error"] = "passthrough_not_alive"
                return False, "passthrough_not_alive"
            try:
                writer = getattr(rec.get("handle"), "write", None)
                if callable(writer):
                    writer(data)
                size = len(data) if data else 0
                rec["frames"] += 1
                rec["bytes"] += size
                self._counters["frames"] += 1
                self._counters["bytes"] += size
            except Exception as exc:
                rec["error"] = f"passthrough_write_error: {exc}"
                self._last_error = rec["error"]
                self._counters["errors"] += 1
                return False, rec["error"]
            return True, ""

    def recover(self):
        with self._lock:
            rec = self._active
            if rec is None:
                return False, "passthrough_not_started"
            _stop(rec.get("handle"))
            handle, reason = self._spawn_locked(
                rec.get("input_device"), rec.get("output_device"), self.std)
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

    def confirm_output(self):
        with self._lock:
            rec = self._active
            if rec is None:
                self._counters["confirm_failed"] += 1
                return False, "passthrough_not_started"
            if not _alive(rec.get("handle")):
                self._counters["confirm_failed"] += 1
                return False, "passthrough_not_alive"
            self._counters["confirm_ok"] += 1
            return True, ""

    def confirm_stopped(self):
        with self._lock:
            rec = self._active
            if rec is not None and _alive(rec.get("handle")):
                return False, "passthrough_still_alive"
            return True, ""

    def snapshot(self):
        with self._lock:
            rec = self._active
            available = self.available()
            return {
                "phase": PHASE5_PHASE,
                "name": self.name,
                "simulated": bool(self.simulated),
                "available": bool(available),
                "hardware_required": (not available) and not self.simulated,
                "hardware_verified": bool(self._hardware_verified),
                "hardware_note": PASSTHROUGH_HARDWARE_MESSAGE,
                "active": ({
                    "input_device": rec.get("input_device", ""),
                    "output_device": rec.get("output_device", ""),
                    "alive": bool(_alive(rec.get("handle"))),
                    "started_at": rec.get("started_at"),
                    "frames": rec.get("frames", 0),
                    "bytes": rec.get("bytes", 0),
                    "error": rec.get("error", ""),
                } if rec is not None else None),
                "counters": dict(self._counters),
                "last_error": self._last_error,
                "clock": "time.monotonic",
            }


class SimulatedPassthrough(Passthrough):
    """시뮬레이션 패스스루 — 시험 전용, 실장비 검증 아님."""

    name = "SimulatedPassthrough"
    simulated = True

    def __init__(self, event_bus=None, *, std=None, clock=time.monotonic,
                 fail_start=False):
        self._sim_fail_start = bool(fail_start)
        super().__init__(event_bus=event_bus, runner=self._sim_runner, std=std,
                         clock=clock, hardware_verified=False)

    def _sim_runner(self, input_device, output_device, std):
        handle = _PassHandle(input_device, output_device, std,
                             fail_start=self._sim_fail_start)
        return handle if handle.alive else None


__all__ = [
    "Passthrough",
    "SimulatedPassthrough",
    "PASSTHROUGH_HARDWARE_MESSAGE",
]
