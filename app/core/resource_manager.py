"""Broadcast OS Resource Manager — CPU/RAM/디스크/GPU 감시·가드 (Phase 2).

- 표준 라이브러리만으로 CPU·RAM·디스크를 샘플링하고, ``psutil`` 이 있으면
  안전하게 사용한다. ``nvidia-smi`` 가 있을 때만 GPU 사용률을 읽는다.
- 임계치를 넘으면 EventBus 로 경고 이벤트를 보낸다.
  * 저장 공간 부족 → 경고/녹화 차단 가드(``block_recording``)
  * GPU 과부하 → CPU 경로 폴백 권고(``cpu_fallback`` /
    ``RESOURCE_GPU_FALLBACK_RECOMMENDED``)
- 논리적 자원 락/예약(배타·공유, TTL)을 관리하고 조회한다.

이 모듈은 Phase 2 에서는 읽기 전용 감시·조회 중심이며, 실제 엔진 연결은
Phase 3 이후 각 엔진이 예약·가드를 호출하도록 확장한다.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

from .event_bus import EVENT_GPU_FALLBACK_RECOMMENDED, EVENT_RESOURCE_WARNING

_AUTO = object()

MB = 1024 * 1024
GB = 1024 * MB
# 기존 server.py DISK_BLOCK_BYTES / DISK_WARN_BYTES 와 같은 기준
DEFAULT_DISK_CRITICAL_BYTES = 200 * MB
DEFAULT_DISK_WARN_BYTES = 2 * GB


@dataclass
class ResourceThresholds:
    cpu_warn_percent: float = 85.0
    ram_warn_percent: float = 85.0
    disk_warn_bytes: int = DEFAULT_DISK_WARN_BYTES
    disk_critical_bytes: int = DEFAULT_DISK_CRITICAL_BYTES
    gpu_warn_percent: float = 85.0
    gpu_fallback_percent: float = 95.0

    def to_dict(self):
        return asdict(self)


def _iso_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _resolve_psutil(psutil_module):
    if psutil_module is _AUTO:
        try:
            import psutil  # type: ignore
            return psutil
        except Exception:
            return None
    if psutil_module is None or psutil_module is False:
        return None
    return psutil_module


class ResourceManager:
    """스레드 안전한 자원 샘플러·가드·논리 예약 관리자."""

    def __init__(self, event_bus=None, *, thresholds=None, disk_path=None,
                 psutil_module=_AUTO, cpu_probe=None, ram_probe=None,
                 disk_probe=None, gpu_probe=None, clock=None):
        self.event_bus = event_bus
        self._lock = threading.RLock()
        self.thresholds = thresholds if thresholds is not None else ResourceThresholds()
        self._disk_path = str(disk_path) if disk_path else os.getcwd()
        self._psutil = _resolve_psutil(psutil_module)
        self._cpu_probe = cpu_probe
        self._ram_probe = ram_probe
        self._disk_probe = disk_probe
        self._gpu_probe = gpu_probe
        self._clock = clock if callable(clock) else time.monotonic
        self._last_sample = None
        self._last_sample_at = None
        self._last_warnings = []
        self._last_signature = set()
        self._warnings_history = deque(maxlen=200)
        self._reservations = {}
        self._sample_count = 0

    # ---- 프로브(기본값: 표준 라이브러리 + 선택적 psutil) ------------------
    def _probe_cpu(self):
        if self._cpu_probe is not None:
            try:
                return self._cpu_probe()
            except Exception:
                return None
        ps = self._psutil
        if ps is not None:
            try:
                return float(ps.cpu_percent(interval=None))
            except Exception:
                pass
        if hasattr(os, "getloadavg"):
            try:
                load = float(os.getloadavg()[0])
                ncpu = os.cpu_count() or 1
                return min(100.0, round(load / ncpu * 100.0, 1))
            except Exception:
                return None
        return None

    def _probe_ram(self):
        if self._ram_probe is not None:
            try:
                return self._normalize_ram(self._ram_probe())
            except Exception:
                return None
        ps = self._psutil
        if ps is not None:
            try:
                vm = ps.virtual_memory()
                return {
                    "percent": float(vm.percent),
                    "total_bytes": int(vm.total),
                    "available_bytes": int(vm.available),
                }
            except Exception:
                pass
        # Linux /proc/meminfo 폴백 (Windows/macOS 는 psutil 없으면 미상)
        try:
            info = {}
            with open("/proc/meminfo", "r", encoding="utf-8") as fh:
                for line in fh:
                    key, _, rest = line.partition(":")
                    parts = rest.strip().split()
                    if parts:
                        info[key.strip()] = int(parts[0]) * 1024
            total = info.get("MemTotal")
            avail = info.get("MemAvailable", info.get("MemFree"))
            if total and avail is not None:
                return {
                    "percent": round((total - avail) / total * 100.0, 1),
                    "total_bytes": total,
                    "available_bytes": avail,
                }
        except Exception:
            return None
        return None

    @staticmethod
    def _normalize_ram(raw):
        if raw is None:
            return None
        if isinstance(raw, (int, float)):
            return {"percent": float(raw), "total_bytes": None,
                    "available_bytes": None}
        if isinstance(raw, dict):
            out = dict(raw)
            if "percent" not in out and "total" in out and "available" in out:
                total = out["total"] or 0
                out["percent"] = (round((total - out["available"]) / total * 100.0, 1)
                                  if total else None)
            out.setdefault("percent", None)
            out.setdefault("total_bytes", out.get("total"))
            out.setdefault("available_bytes", out.get("available"))
            return out
        return None

    def _probe_disk(self, path=None):
        if self._disk_probe is not None:
            try:
                return self._disk_probe(path or self._disk_path)
            except Exception:
                return None
        target = path or self._disk_path
        try:
            usage = shutil.disk_usage(str(target))
            total = int(usage.total)
            used = int(usage.used)
            free = int(usage.free)
            return {
                "path": str(target),
                "total_bytes": total,
                "used_bytes": used,
                "free_bytes": free,
                "percent": round(used / total * 100.0, 1) if total else None,
            }
        except Exception:
            return None

    def _probe_gpu(self):
        if self._gpu_probe is not None:
            try:
                return self._normalize_gpu(self._gpu_probe())
            except Exception:
                return None
        exe = shutil.which("nvidia-smi")
        if not exe:
            return None
        try:
            # v2.3.1: Windows GUI(console=False) 빌드에서 nvidia-smi 콘솔 창이 깜박이지 않게
            flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if os.name == "nt" else 0
            extra = {"creationflags": flags} if flags else {}
            out = subprocess.run(
                [exe, "--query-gpu=name,utilization.gpu,memory.used,memory.total",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=1.5, **extra,
            )
            line = (out.stdout or "").strip().splitlines()
            if not line:
                return None
            parts = [p.strip() for p in line[0].split(",")]
            if len(parts) < 4:
                return None
            name, util, mem_used, mem_total = parts[0], float(parts[1]), float(parts[2]), float(parts[3])
            return {
                "name": name,
                "utilization_percent": util,
                "percent": util,
                "memory_used_mb": mem_used,
                "memory_total_mb": mem_total,
            }
        except Exception:
            return None

    @staticmethod
    def _normalize_gpu(raw):
        if raw is None:
            return None
        if isinstance(raw, (int, float)):
            return {"name": "", "utilization_percent": float(raw),
                    "percent": float(raw)}
        if isinstance(raw, dict):
            out = dict(raw)
            util = out.get("utilization_percent", out.get("percent"))
            if util is not None:
                try:
                    util = float(util)
                except (TypeError, ValueError):
                    util = None
            out["utilization_percent"] = util
            out["percent"] = util
            out.setdefault("name", "")
            return out
        return None

    # ---- 샘플링 ---------------------------------------------------------
    def sample(self, disk_path=None):
        """현재 자원 사용량을 샘플링해 dict 로 돌려준다(부작용 없음)."""
        now = self._clock()
        errors = []
        cpu = self._probe_cpu()
        ram = self._probe_ram()
        disk = self._probe_disk(disk_path)
        if disk is None:
            errors.append("disk_unavailable")
        gpu = self._probe_gpu()
        if self._psutil is not None:
            source = "psutil"
        else:
            source = "stdlib"
        result = {
            "timestamp": now,
            "iso_time": _iso_now(),
            "source": source,
            "cpu_percent": cpu,
            "cpu_count": os.cpu_count(),
            "ram_percent": (ram or {}).get("percent"),
            "ram_total_bytes": (ram or {}).get("total_bytes"),
            "ram_available_bytes": (ram or {}).get("available_bytes"),
            "disk": disk or {"path": str(disk_path or self._disk_path),
                             "error": "unavailable"},
            "gpu": gpu,
            "errors": errors,
            "warnings": [],
        }
        with self._lock:
            self._sample_count += 1
        return result

    # ---- 경고 평가 -------------------------------------------------------
    def evaluate(self, sample):
        """샘플을 임계치와 비교해 경고 목록을 만든다(발행은 하지 않음)."""
        t = self.thresholds
        warnings = []
        cpu = sample.get("cpu_percent")
        if cpu is not None and cpu >= t.cpu_warn_percent:
            warnings.append({
                "kind": "cpu", "level": "warning",
                "message": f"CPU 사용률 {cpu:.1f}% (임계 {t.cpu_warn_percent:.0f}%)",
                "value": cpu, "threshold": t.cpu_warn_percent, "action": "",
            })
        ram = sample.get("ram_percent")
        if ram is not None and ram >= t.ram_warn_percent:
            warnings.append({
                "kind": "ram", "level": "warning",
                "message": f"RAM 사용률 {ram:.1f}% (임계 {t.ram_warn_percent:.0f}%)",
                "value": ram, "threshold": t.ram_warn_percent, "action": "",
            })
        disk = sample.get("disk") or {}
        free = disk.get("free_bytes")
        if free is not None:
            if free <= t.disk_critical_bytes:
                warnings.append({
                    "kind": "disk", "level": "critical",
                    "message": (f"저장 공간 부족: 남은 공간 {free / MB:.0f}MB "
                                f"(차단 기준 {t.disk_critical_bytes / MB:.0f}MB)"),
                    "value": free, "threshold": t.disk_critical_bytes,
                    "action": "block_recording",
                })
            elif free <= t.disk_warn_bytes:
                warnings.append({
                    "kind": "disk", "level": "warning",
                    "message": (f"저장 공간 부족 경고: 남은 공간 {free / GB:.2f}GB "
                                f"(경고 기준 {t.disk_warn_bytes / GB:.0f}GB)"),
                    "value": free, "threshold": t.disk_warn_bytes,
                    "action": "warn_storage",
                })
        gpu = sample.get("gpu") or {}
        util = gpu.get("utilization_percent", gpu.get("percent"))
        if util is not None:
            if util >= t.gpu_fallback_percent:
                warnings.append({
                    "kind": "gpu", "level": "critical",
                    "message": (f"GPU 과부하 {util:.1f}% — CPU 경로 폴백 권고 "
                                f"(기준 {t.gpu_fallback_percent:.0f}%)"),
                    "value": util, "threshold": t.gpu_fallback_percent,
                    "action": "cpu_fallback",
                    "recommendation": "switch_to_cpu_path",
                })
            elif util >= t.gpu_warn_percent:
                warnings.append({
                    "kind": "gpu", "level": "warning",
                    "message": f"GPU 사용률 {util:.1f}% (임계 {t.gpu_warn_percent:.0f}%)",
                    "value": util, "threshold": t.gpu_warn_percent,
                    "action": "cpu_fallback_consider",
                })
        return warnings

    def poll(self, disk_path=None, max_age=0.0):
        """샘플링·평가·경고 발행 후 결과를 돌려준다.

        ``max_age`` 가 0 보다 크면 그 시간 안의 캐시 샘플을 재사용한다.
        같은 경고가 반복될 때는 이벤트를 다시 발행하지 않는다(중복 방지).
        """
        now = self._clock()
        with self._lock:
            if (max_age and self._last_sample is not None
                    and self._last_sample_at is not None
                    and (now - self._last_sample_at) < max_age):
                cached = dict(self._last_sample)
                cached["warnings"] = [dict(w) for w in self._last_warnings]
                return cached
        sample = self.sample(disk_path)
        warnings = self.evaluate(sample)
        sample["warnings"] = warnings
        signature = {(w["kind"], w["level"], w.get("action", "")) for w in warnings}
        with self._lock:
            new_warnings = [dict(w) for w in warnings
                            if (w["kind"], w["level"], w.get("action", ""))
                            not in self._last_signature]
            self._last_signature = signature
            self._last_sample = dict(sample)
            self._last_sample_at = self._clock()
            self._last_warnings = [dict(w) for w in warnings]
            for w in warnings:
                rec = dict(w)
                rec["timestamp"] = sample["timestamp"]
                self._warnings_history.append(rec)
        for w in new_warnings:
            self._publish_warning(w)
        return sample

    def _publish_warning(self, warning):
        if self.event_bus is None:
            return
        payload = {
            "kind": warning.get("kind", ""),
            "level": warning.get("level", "warning"),
            "message": warning.get("message", ""),
            "value": warning.get("value"),
            "threshold": warning.get("threshold"),
            "action": warning.get("action", ""),
        }
        if warning.get("recommendation"):
            payload["recommendation"] = warning["recommendation"]
        self.event_bus.publish(
            EVENT_RESOURCE_WARNING, engine="resource_manager", state="",
            item_id="", **payload)
        if warning.get("kind") == "gpu" and warning.get("action") == "cpu_fallback":
            self.event_bus.publish(
                EVENT_GPU_FALLBACK_RECOMMENDED, engine="resource_manager",
                state="", item_id="",
                recommendation="switch_to_cpu_path",
                gpu_percent=warning.get("value"))

    # ---- 저장 공간 가드 ---------------------------------------------------
    def check_disk_guard(self, path=None, required_bytes=0):
        """저장 공간 가드: 녹화 시작 가능 여부와 경고 수준을 돌려준다."""
        disk = self._probe_disk(path)
        if disk is None or disk.get("free_bytes") is None:
            return {"ok": False, "level": "critical", "free_bytes": None,
                    "required_bytes": int(required_bytes or 0),
                    "message": "저장 장치의 남은 공간을 확인할 수 없습니다."}
        free = int(disk["free_bytes"])
        need = int(required_bytes or 0)
        crit = self.thresholds.disk_critical_bytes
        warn = self.thresholds.disk_warn_bytes
        if free <= crit or free < need:
            return {"ok": False, "level": "critical", "free_bytes": free,
                    "required_bytes": need,
                    "message": f"저장 공간이 부족해 녹화를 시작할 수 없습니다. 남은 공간 {free / MB:.0f}MB"}
        if free <= warn:
            return {"ok": True, "level": "warning", "free_bytes": free,
                    "required_bytes": need,
                    "message": f"저장 공간 경고: 남은 공간 {free / GB:.2f}GB"}
        return {"ok": True, "level": "ok", "free_bytes": free,
                "required_bytes": need, "message": ""}

    def can_record(self, path=None, required_bytes=0):
        verdict = self.check_disk_guard(path, required_bytes)
        return bool(verdict["ok"]), verdict.get("message", "")

    # ---- 논리적 자원 락/예약 ----------------------------------------------
    def _prune_locked(self, now):
        for resource in list(self._reservations.keys()):
            owners = self._reservations[resource]
            for owner in list(owners.keys()):
                exp = owners[owner].get("expires_at")
                if exp is not None and exp <= now:
                    owners.pop(owner, None)
            if not owners:
                self._reservations.pop(resource, None)

    def reserve(self, resource, owner, amount=1.0, exclusive=True, ttl=None,
                note=""):
        """자원 예약. 배타 예약이 있는데 다른 배타/공유 요청이 오면 거부."""
        resource = str(resource or "").strip()
        owner = str(owner or "").strip()
        if not resource or not owner:
            return {"ok": False, "reason": "invalid_reservation"}
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            owners = self._reservations.setdefault(resource, {})
            mine = owners.get(owner)
            record = {
                "resource": resource,
                "owner": owner,
                "amount": float(amount),
                "exclusive": bool(exclusive),
                "acquired_at": (mine["acquired_at"] if mine else now),
                "expires_at": (now + float(ttl) if ttl else None),
                "note": str(note or ""),
            }
            others = [r for o, r in owners.items() if o != owner]
            conflict = any(r.get("exclusive") for r in others) or (
                bool(exclusive) and bool(others))
            if conflict:
                return {"ok": False, "reason": "resource_busy",
                        "holders": sorted(r["owner"] for r in others)}
            owners[owner] = record
            return {"ok": True, "reason": "reserved", "reservation": dict(record)}

    def release(self, resource, owner):
        resource = str(resource or "")
        owner = str(owner or "")
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            owners = self._reservations.get(resource)
            if not owners or owner not in owners:
                return False
            owners.pop(owner, None)
            if not owners:
                self._reservations.pop(resource, None)
            return True

    def release_owner(self, owner):
        owner = str(owner or "")
        now = self._clock()
        removed = 0
        with self._lock:
            self._prune_locked(now)
            for resource in list(self._reservations.keys()):
                owners = self._reservations[resource]
                if owner in owners:
                    owners.pop(owner, None)
                    removed += 1
                if not owners:
                    self._reservations.pop(resource, None)
        return removed

    def reservations(self, resource=None):
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            if resource is not None:
                owners = self._reservations.get(str(resource), {})
                return {o: dict(r) for o, r in owners.items()}
            return {res: {o: dict(r) for o, r in owners.items()}
                    for res, owners in self._reservations.items()}

    def is_reserved(self, resource):
        return bool(self.reservations(resource))

    # ---- 스냅샷 ---------------------------------------------------------
    def snapshot(self):
        with self._lock:
            return {
                "last_sample": (dict(self._last_sample)
                                if self._last_sample is not None else None),
                "thresholds": self.thresholds.to_dict(),
                "warnings": [dict(w) for w in self._last_warnings],
                "reservations": self.reservations(),
                "sample_count": self._sample_count,
            }


__all__ = [
    "ResourceManager",
    "ResourceThresholds",
    "DEFAULT_DISK_CRITICAL_BYTES",
    "DEFAULT_DISK_WARN_BYTES",
]
