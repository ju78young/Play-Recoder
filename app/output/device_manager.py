"""Device Manager — DeckLink / UltraStudio / GPU / 오디오 출력 장치 배정 (Phase 5).

방송 출력에 쓰는 장치를 한 곳에서 탐지·배정하고, 실제 장치가 없으면
**fail-closed** 로 ``HARDWARE_REQUIRED`` 를 돌려준다.

| 장치 | 역할 배정 규칙 |
| --- | --- |
| DeckLink Duo 2 (4포트, 이름 끝 ``(1)``~``(4)``) | 기본 1=``pgm_out``, 2=``rec_in``, 3=``passthrough_out``, 4=``none`` (v2.0.6~ 기본값, 설정에서 자유 변경) |
| UltraStudio 4K Mini (1포트, 입·출력 동시 = full duplex) | ``pgm_out``·``rec_in`` 을 같은 장치로 자동 배정, 물리 PVW 없이 화면 PVW |
| UltraStudio Mini Recorder / Mini Monitor | 입력 전용 → ``rec_in`` / 출력 전용 → ``pgm_out`` |
| HyperDeck (TCP 9993) | :meth:`DeviceManager.register_device` 로 통합 장치 레지스트리에 등록(type=``hyperdeck``) |

- 기본 포트 역할은 이 모듈의 :data:`DEFAULT_PORT_ROLES` 가 **단일 원천**이다.
  ``server.py`` 의 ``DEFAULT_SETTINGS``·``normalize_decklink_ports`` 도 같은
  상수를 쓰므로 두 곳의 기본값이 어긋나지 않는다.
  (v2.0.0 스위처 개조 때의 ``1·2 입력 / 3 PGM / 4 PVW`` 배치는 
  ``decklink_ports`` 설정으로 그대로 지정할 수 있으며, v2.0.6 부터의
  기본값은 ``1 PGM / 2 하이퍼덱 입력 / 3 패스스루 / 4 예비`` 이다.)

- 이 모듈은 장치를 **탐지·배정만** 한다. 실제 SDI 출력 시작·정지·복구·확인은
  :class:`~app.output.sdi_controller.SDIController` 가 맡는다.
- 장치 프로브(``probe``)를 연결하지 않으면 장치가 없는 것으로 보고
  ``available=False``·``hardware_required=True`` 로 표시한다(실장비 없이 성공을
  가장하지 않는다 — HARDWARE_REQUIRED).
- 기존 ``server.py`` 의 포트 정규화·장치 점검 코드는 건드리지 않는다.
"""
from __future__ import annotations

import re
import threading
import time

PHASE5_PHASE = "phase5-output"
HARDWARE_REQUIRED = "HARDWARE_REQUIRED"
HARDWARE_REQUIRED_MESSAGE = (
    "HARDWARE_REQUIRED: 실제 DeckLink/UltraStudio SDI 출력·장치 배정은 실장비에서 "
    "확인해야 합니다 (소프트웨어 시뮬레이션 시험과 별도)"
)

PORT_ROLES = ("pgm_out", "rec_in", "passthrough_out", "pvw_out", "monitor_out", "none")
OUTPUT_ROLES = frozenset({"pgm_out", "pvw_out", "passthrough_out", "monitor_out"})
_INPUT_ROLES = frozenset({"rec_in"})
ROLE_ALIASES = {"input": "rec_in", "output": "pgm_out", "passthrough": "passthrough_out",
                "spare": "none"}
# v2.4.1: 기본 포트 역할의 단일 원천 (server.py 도 이 상수를 가져다 쓴다)
DEFAULT_PORT_ROLES = {1: "pgm_out", 2: "rec_in", 3: "passthrough_out", 4: "none"}
# 하위 호환(기존 이름)
_OUTPUT_ROLES = OUTPUT_ROLES
_ROLE_ALIASES = ROLE_ALIASES
_DEFAULT_PORT_ROLES = DEFAULT_PORT_ROLES
_ROMAN_NUMBERED = re.compile(r"\(\d+\)\s*$")


def normalize_port_role(port, raw_role=""):
    """포트(1~4)의 역할을 하나의 규칙으로 정규화한다.

    빈 값이나 알 수 없는 역할은 :data:`DEFAULT_PORT_ROLES` 의 기본값으로 돌아간다.
    """
    try:
        num = int(port)
    except (TypeError, ValueError):
        num = 0
    default = DEFAULT_PORT_ROLES.get(num, "none")
    role = str(raw_role or "").strip()
    if not role:
        return default
    role = ROLE_ALIASES.get(role, role)
    return role if role in PORT_ROLES else default


def _result(ok, reason="", **extra):
    out = {"ok": bool(ok), "reason": str(reason or "")}
    out.update(extra)
    return out


def _normalize_device(raw):
    """장치 정보 dict 를 정규화한다 (``server.decklink_devices_detail`` 항목과 호환)."""
    raw = dict(raw or {})
    name = str(raw.get("name") or "").strip()
    numbered = bool(raw.get("numbered", bool(_ROMAN_NUMBERED.search(name))))
    if "input" in raw or "can_in" in raw:
        can_in = bool(raw.get("input", raw.get("can_in", False)))
    else:
        can_in = True
    if "output" in raw or "can_out" in raw:
        can_out = bool(raw.get("output", raw.get("can_out", False)))
    else:
        can_out = True
    full = bool(raw.get("full_duplex",
                        (can_in and can_out and not numbered and bool(name))))
    if full:
        kind = "full_duplex"
    elif can_in and can_out:
        kind = "duplex"
    elif can_in:
        kind = "input_only"
    elif can_out:
        kind = "output_only"
    else:
        kind = "unknown"
    label = str(raw.get("label") or {
        "full_duplex": "입력+출력 동시 사용 (풀 듀플렉스)",
        "duplex": "입력/출력 겸용 (한 포트는 한 번에 하나)",
        "input_only": "입력 전용 (녹화)",
        "output_only": "출력 전용 (PGM 송출)",
        "unknown": "입출력 정보 없음",
    }.get(kind, "입출력 정보 없음"))
    return {
        "name": name,
        "input": can_in,
        "output": can_out,
        "kind": kind,
        "label": label,
        "full_duplex": full,
        "numbered": numbered,
    }


class DeviceManager:
    """DeckLink·UltraStudio·GPU·오디오 장치 탐지와 포트 역할 배정.

    Parameters
    ----------
    probe : callable(force=False) -> list[dict] | None
        장치 목록을 돌려주는 프로브. ``server.decklink_devices_detail`` 같은 함수를
        주입할 수 있다. 없으면 장치 없음(``HARDWARE_REQUIRED``)으로 본다.
    devices : list[dict] | None
        정적 장치 목록(시험·시뮬레이션용). 주면 ``probe`` 보다 우선한다.
    settings : dict | None
        ``decklink_ports`` 설정이 든 dict (기존 설정 형식과 호환).
    gpu_probe, audio_probe : callable | None
        GPU·오디오 포트 상태를 돌려주는 프로브(선택).
    """

    name = "DeviceManager"

    def __init__(self, event_bus=None, *, probe=None, devices=None, settings=None,
                 gpu_probe=None, audio_probe=None, clock=time.monotonic):
        self.event_bus = event_bus
        self._probe = probe if callable(probe) else None
        self._static_devices = ([_normalize_device(d) for d in devices]
                                if devices is not None else None)
        self._settings = dict(settings or {})
        self._gpu_probe = gpu_probe if callable(gpu_probe) else None
        self._audio_probe = audio_probe if callable(audio_probe) else None
        self.clock = clock
        self._lock = threading.RLock()
        self._devices = None
        self._discovered_at = None
        self._discovery_error = ""
        self._assignment = None
        self._registry = {}          # v2.4.1: 통합 장치 레지스트리 (device_id -> record)
        self._lock_manager = None    # v2.4.1: HardwareLockManager (소유자·임대 표시)
        self._counters = {
            "discover": 0,
            "hardware_required": 0,
            "assign": 0,
            "assign_blocked": 0,
            "discover_errors": 0,
            "registry_register": 0,
            "registry_unregister": 0,
        }

    # ---- 통합 장치 레지스트리 (v2.4.1) -------------------------------------
    def set_probes(self, probe=None, gpu_probe=None, audio_probe=None):
        """탐지 프로브를 바꿔 끼운다(서버가 캐시된 DeckLink 목록을 넘길 때)."""
        with self._lock:
            if probe is not None:
                self._probe = probe if callable(probe) else None
            if gpu_probe is not None:
                self._gpu_probe = gpu_probe if callable(gpu_probe) else None
            if audio_probe is not None:
                self._audio_probe = audio_probe if callable(audio_probe) else None
            self._devices = None
            self._assignment = None

    def bind_lock_manager(self, lock_manager):
        """HardwareLockManager 와 연결해 레지스트리에 현재 소유자·임대를 표시한다."""
        with self._lock:
            self._lock_manager = lock_manager

    def _new_registry_record(self, device_id, device_type, **fields):
        now = self.clock()
        rec = {
            "device_id": str(device_id),
            "device_type": str(device_type),
            "model": str(fields.get("model") or ""),
            "name": str(fields.get("name") or device_id),
            "input_channels": int(fields.get("input_channels") or 0),
            "output_channels": int(fields.get("output_channels") or 0),
            "audio_channels": int(fields.get("audio_channels") or 0),
            "supported_formats": list(fields.get("supported_formats") or []),
            "current_mode": str(fields.get("current_mode") or ""),
            "clock_source": str(fields.get("clock_source") or ""),
            "resource_capacity": int(fields.get("resource_capacity") or 1),
            "device_status": str(fields.get("device_status") or fields.get("status") or "unknown"),
            "status": str(fields.get("status") or "unknown"),
            "connected": fields.get("connected"),
            "hardware_required": bool(fields.get("hardware_required", False)),
            "host": str(fields.get("host") or ""),
            "port": fields.get("port"),
            "capabilities": list(fields.get("capabilities") or []),
            "resources": list(fields.get("resources") or [device_id]),
            "metadata": dict(fields.get("metadata") or {}),
            "registered_at": now,
            "updated_at": now,
        }
        return rec

    def register_device(self, entry):
        """장치를 통합 레지스트리에 등록·갱신한다.

        ``entry`` 필드: ``device_id``, ``device_type``(decklink/hyperdeck/...),
        ``model``, ``host``, ``port``, ``status``, ``connected``,
        ``capabilities``, ``resources``, 그 밖의 메타정보.
        """
        entry = dict(entry or {})
        device_id = str(entry.get("device_id") or "").strip()
        if not device_id:
            return _result(False, "device_id_required")
        with self._lock:
            old = self._registry.get(device_id) or {}
            merged = dict(old)
            merged.update(entry)
            merged["device_id"] = device_id
            merged["device_type"] = str(merged.get("device_type") or "unknown")
            rec = self._new_registry_record(
                device_id, merged["device_type"],
                model=merged.get("model", old.get("model", "")),
                name=merged.get("name", old.get("name", device_id)),
                input_channels=merged.get("input_channels", old.get("input_channels", 0)),
                output_channels=merged.get("output_channels", old.get("output_channels", 0)),
                audio_channels=merged.get("audio_channels", old.get("audio_channels", 0)),
                supported_formats=merged.get("supported_formats", old.get("supported_formats")),
                current_mode=merged.get("current_mode", old.get("current_mode", "")),
                clock_source=merged.get("clock_source", old.get("clock_source", "")),
                resource_capacity=merged.get("resource_capacity", old.get("resource_capacity", 1)),
                device_status=merged.get("device_status", merged.get("status", old.get("device_status", "unknown"))),
                status=merged.get("status", old.get("status", "unknown")),
                connected=merged.get("connected", old.get("connected")),
                hardware_required=merged.get("hardware_required", old.get("hardware_required", False)),
                host=merged.get("host", old.get("host", "")),
                port=merged.get("port", old.get("port")),
                capabilities=merged.get("capabilities", old.get("capabilities")),
                resources=merged.get("resources", old.get("resources")),
                metadata=merged.get("metadata", old.get("metadata")),
            )
            rec["registered_at"] = old.get("registered_at", rec["registered_at"])
            self._registry[device_id] = rec
            self._counters["registry_register"] += 1
            return _result(True, "registered", device=dict(rec))

    def unregister_device(self, device_id):
        with self._lock:
            out = self._registry.pop(str(device_id or ""), None)
            if out is not None:
                self._counters["registry_unregister"] += 1
            return out is not None

    def registered_device(self, device_id):
        with self._lock:
            rec = self._registry.get(str(device_id or ""))
            return dict(rec) if rec is not None else None

    def _sync_discovered_locked(self, devices):
        """탐지된 DeckLink/UltraStudio 장치를 통합 레지스트리에 반영한다."""
        for did in [k for k in list(self._registry.keys()) if k.startswith("decklink:")]:
            self._registry.pop(did, None)
        for d in devices or []:
            name = str(d.get("name") or "").strip()
            if not name:
                continue
            caps = []
            if d.get("input"):
                caps.append("input")
            if d.get("output"):
                caps.append("output")
            full = bool(d.get("full_duplex"))
            if full:
                resources = []
                if d.get("output"):
                    resources.append(f"decklink.device:{name}:out")
                if d.get("input"):
                    resources.append(f"decklink.device:{name}:in")
            else:
                resources = [f"decklink.device:{name}"]
            did = f"decklink:{name}"
            self._registry[did] = self._new_registry_record(
                did, "decklink", model=name, name=name,
                input_channels=1 if d.get("input") else 0,
                output_channels=1 if d.get("output") else 0,
                capabilities=caps, resources=resources,
                status="available", connected=True,
                hardware_required=False,
                metadata={"kind": d.get("kind", ""),
                          "full_duplex": full,
                          "numbered": bool(d.get("numbered"))})

    def sync_decklink_detail(self, detail):
        """서버가 방금 받은 DeckLink 상세 목록을 레지스트리에 맞춘다."""
        devices = []
        for item in (detail or []):
            if not isinstance(item, dict) or not str(item.get("name") or "").strip():
                continue
            devices.append(_normalize_device(item))
        with self._lock:
            self._devices = devices
            self._discovered_at = self.clock()
            self._sync_discovered_locked(devices)
        return len(devices)

    def registry(self):
        """통합 장치 레지스트리(읽기 전용) — 현재 소유자·임대 정보를 붙여 돌려준다."""
        with self._lock:
            now = self.clock()
            entries = []
            lm = self._lock_manager
            for did, rec in self._registry.items():
                out = dict(rec)
                out["capabilities"] = list(rec.get("capabilities") or [])
                out["resources"] = list(rec.get("resources") or [])
                out["metadata"] = dict(rec.get("metadata") or {})
                lease = None
                if lm is not None:
                    for res in out["resources"]:
                        lease = lm.owner_of(res)
                        if lease:
                            break
                out["current_owner"] = lease.get("owner") if lease else None
                out["lease_id"] = lease.get("lease_id") if lease else None
                out["lease_expires_at"] = lease.get("expires_at") if lease else None
                out["lease_ttl"] = lease.get("ttl") if lease else None
                out["lease_priority"] = lease.get("priority") if lease else None
                out["lease_remaining"] = (
                    None if not lease or lease.get("expires_at") is None
                    else max(0.0, round(lease["expires_at"] - now, 3)))
                out["locked"] = bool(lease)
                entries.append(out)
            entries.sort(key=lambda e: (0 if e.get("device_type") == "hyperdeck" else 1,
                                        e.get("device_id", "")))
            return entries

    # ---- 탐지 -----------------------------------------------------------
    def discover(self, force=False):
        """장치 목록을 돌려준다. 프로브 예외는 격리하고 빈 목록으로 둔다."""
        with self._lock:
            if self._static_devices is not None:
                self._devices = [dict(d) for d in self._static_devices]
                self._discovered_at = self.clock()
                self._sync_discovered_locked(self._devices)
                return [dict(d) for d in self._devices]
            if self._devices is not None and not force:
                return [dict(d) for d in self._devices]
            self._counters["discover"] += 1
            raw = []
            self._discovery_error = ""
            if self._probe is not None:
                try:
                    try:
                        raw = self._probe(force=force) or []
                    except TypeError:
                        raw = self._probe() or []
                except Exception as exc:   # 탐지 실패가 기동을 막지 않는다
                    raw = []
                    self._discovery_error = f"{type(exc).__name__}: {exc}"
                    self._counters["discover_errors"] += 1
            devices = []
            for item in raw:
                if isinstance(item, dict):
                    d = _normalize_device(item)
                    if d["name"]:
                        devices.append(d)
            self._devices = devices
            self._discovered_at = self.clock()
            self._sync_discovered_locked(devices)
            if not any(d["output"] for d in devices):
                self._counters["hardware_required"] += 1
            return [dict(d) for d in self._devices]

    def devices(self, force=False):
        return self.discover(force=force)

    def outputs(self):
        return [d for d in self.discover() if d.get("output")]

    def inputs(self):
        return [d for d in self.discover() if d.get("input")]

    def output_available(self):
        return bool(self.outputs())

    def input_available(self):
        return bool(self.inputs())

    def hardware_available(self):
        return self.output_available()

    # ---- 배정 -----------------------------------------------------------
    def assign(self, ports=None, settings=None, force=False):
        """포트 역할을 배정하고 충돌·미지원을 fail-closed 로 검사한다."""
        with self._lock:
            devices = self.discover(force=force)
            by_name = {d["name"]: d for d in devices}
            cfg = dict(settings if settings is not None else self._settings)
            raw = ports if ports is not None else cfg.get("decklink_ports")

            # 1) 포트 목록 정규화 (기존 server.normalize_decklink_ports 와 같은 형식)
            normalized = []
            by_port = {}
            if isinstance(raw, list):
                for e in raw:
                    if isinstance(e, dict) and e.get("port") in (1, 2, 3, 4):
                        by_port[e["port"]] = e
            for num in (1, 2, 3, 4):
                e = dict(by_port.get(num) or {})
                role = normalize_port_role(num, e.get("role"))
                device = str(e.get("device") or "").strip()
                normalized.append({"port": num, "role": role,
                                   "enabled": role != "none", "device": device})

            # 2) 포트에 장치가 비어 있으면 장치 목록 순서대로 자동 배정
            #    (Duo 2: (1)~(4) / 1포트 UltraStudio: 같은 장치를 입·출력에 자동)
            used = {e["device"] for e in normalized if e["device"]}
            numbered = bool(devices) and all(d.get("numbered") for d in devices)
            auto_roles = {}
            if len(devices) == 1 and devices[0].get("full_duplex"):
                only = devices[0]["name"]
                auto_roles = {"pgm_out": only, "rec_in": only, "full_duplex": True}
            elif len(devices) == 2 and all(d.get("full_duplex") for d in devices):
                auto_roles = {"pgm_out": devices[0]["name"],
                              "rec_in": devices[1]["name"], "full_duplex": False}
            elif not numbered:
                outs = [d["name"] for d in devices if d.get("output")]
                ins = [d["name"] for d in devices if d.get("input")]
                if outs:
                    auto_roles["pgm_out"] = outs[0]
                if ins:
                    auto_roles["rec_in"] = ins[0]

            for e in normalized:
                if e["role"] == "none":
                    continue
                if not e["device"]:
                    # Duo 2 4포트(이름 끝 (1)~(4))는 포트 번호 순서대로 장치를 고른다
                    if numbered and e["port"] <= len(devices):
                        e["device"] = devices[e["port"] - 1]["name"]
                        used.add(e["device"])
                    elif e["role"] in auto_roles:
                        e["device"] = auto_roles[e["role"]]
                        used.add(e["device"])
            for e in normalized:
                if e["role"] == "rec_in" and e["enabled"] and not e["device"]:
                    auto = auto_roles.get("rec_in")
                    if auto:
                        e["device"] = auto
                if e["role"] == "passthrough_out" and e["enabled"] and not e["device"]:
                    # 패스스루는 rec_in 포트에서 들어온 입력을 그대로 내보낸다
                    e["from_port"] = next(
                        (x["port"] for x in normalized if x["role"] == "rec_in"), 2)
            full_duplex = bool(auto_roles.get("full_duplex"))

            # 3) 검증 — 역할별 장치 능력·중복 점검 (fail-closed)
            problems = []
            roles = {}
            seen_output = {}
            for e in normalized:
                role = e["role"]
                if role == "none":
                    continue
                device = e["device"]
                if not device:
                    continue
                if devices and device not in by_name:
                    problems.append(f"device_not_found:{device}")
                    continue
                info = by_name.get(device)
                if info is not None:
                    if role in _OUTPUT_ROLES and not info.get("output"):
                        problems.append(f"device_cannot_output:{device}")
                    if role in _INPUT_ROLES and not info.get("input"):
                        problems.append(f"device_cannot_input:{device}")
                if role in _OUTPUT_ROLES:
                    if device in seen_output and role == "pgm_out":
                        problems.append(f"duplicate_output_device:{device}")
                    seen_output[device] = role
                roles[role] = device
            # 한 장치에 입·출력 겹침은 full duplex 만 허용
            if roles.get("pgm_out") and roles.get("rec_in") \
                    and roles["pgm_out"] == roles["rec_in"]:
                dev = by_name.get(roles["pgm_out"])
                if dev is not None and not dev.get("full_duplex"):
                    problems.append("duplex_conflict:" + roles["pgm_out"])
            ok = not problems
            if not ok:
                self._counters["assign_blocked"] += 1
            else:
                self._counters["assign"] += 1
            available = self.hardware_available()
            assignment = {
                "ok": ok,
                "reason": ";".join(problems) if problems else "",
                "ports": normalized,
                "roles": roles,
                "full_duplex": full_duplex,
                "screen_pvw": not bool(roles.get("pvw_out")),
                "device_names": [d["name"] for d in devices],
                "available": bool(available),
                "hardware_required": not bool(available),
                "hardware_note": HARDWARE_REQUIRED_MESSAGE,
                "assigned_at": self.clock(),
            }
            self._assignment = assignment
            return dict(assignment)

    def ensure_assignment(self):
        with self._lock:
            if self._assignment is None:
                return self.assign()
            return dict(self._assignment)

    def set_settings(self, settings):
        with self._lock:
            self._settings = dict(settings or {})
            self._assignment = None
            return self.ensure_assignment()

    def role_device(self, role):
        a = self.ensure_assignment()
        return str(a.get("roles", {}).get(role) or "")

    def device_for(self, role):
        return self.role_device(role)

    def port_for(self, role):
        for e in self.ensure_assignment().get("ports", []):
            if e.get("role") == role:
                return e.get("port", 0)
        return 0

    def require_hardware(self, role="pgm_out"):
        """역할에 실제 장치가 배정·가용한지 확인한다(없으면 HARDWARE_REQUIRED)."""
        info = self.ensure_assignment()
        role = str(role or "pgm_out")
        if role == "pvw_out" and info.get("screen_pvw"):
            return True, ""                        # 물리 PVW 없이 화면 PVW 허용
        device = str(info.get("roles", {}).get(role) or "")
        if not device:
            with self._lock:
                self._counters["hardware_required"] += 1
            return False, f"{HARDWARE_REQUIRED}: {role} 장치가 배정되지 않았습니다"
        if role in _OUTPUT_ROLES and not self.output_available():
            with self._lock:
                self._counters["hardware_required"] += 1
            return False, f"{HARDWARE_REQUIRED}: 출력 가능한 DeckLink/UltraStudio 장치가 없습니다"
        if role in _INPUT_ROLES and not self.input_available():
            with self._lock:
                self._counters["hardware_required"] += 1
            return False, f"{HARDWARE_REQUIRED}: 입력 가능한 DeckLink/UltraStudio 장치가 없습니다"
        return True, ""

    # ---- GPU · 오디오 ----------------------------------------------------
    def gpu_status(self):
        if self._gpu_probe is not None:
            try:
                data = self._gpu_probe()
                if isinstance(data, dict):
                    out = dict(data)
                else:
                    out = {"available": bool(data), "name": str(data or "")}
            except Exception as exc:
                out = {"available": False, "name": "", "error": str(exc)}
        else:
            out = {"available": False, "name": "",
                   "note": "GPU 프로브 미연결 — CPU 경로로 동작(실장비 확인 필요)"}
        out.setdefault("available", False)
        out.setdefault("name", "")
        out.setdefault("hardware_required", not bool(out.get("available")))
        return out

    def audio_status(self):
        if self._audio_probe is not None:
            try:
                data = self._audio_probe()
                out = dict(data) if isinstance(data, dict) else {
                    "outputs": int(data or 0), "inputs": 0}
            except Exception as exc:
                out = {"outputs": 0, "inputs": 0, "error": str(exc)}
        else:
            out = {"outputs": 0, "inputs": 0,
                   "note": "오디오 포트 프로브 미연결 — PPT/SDI 내장 오디오 경로 사용"}
        out.setdefault("outputs", 0)
        out.setdefault("inputs", 0)
        out["available"] = bool(out.get("outputs") or out.get("inputs"))
        return out

    # ---- 스냅샷 ----------------------------------------------------------
    def snapshot(self):
        with self._lock:
            devices = [dict(d) for d in (self._devices or [])]
            assignment = (dict(self._assignment) if self._assignment is not None
                          else None)
            available = any(d.get("output") for d in devices)
            return {
                "phase": PHASE5_PHASE,
                "name": self.name,
                "devices": devices,
                "device_names": [d["name"] for d in devices],
                "outputs": [d["name"] for d in devices if d.get("output")],
                "inputs": [d["name"] for d in devices if d.get("input")],
                "assignment": assignment,
                "available": bool(available),
                "hardware_required": not bool(available),
                "hardware_note": HARDWARE_REQUIRED_MESSAGE,
                "discovery_error": self._discovery_error,
                "gpu": self.gpu_status(),
                "audio": self.audio_status(),
                "registry": self.registry(),
                "counters": dict(self._counters),
                "clock": "time.monotonic",
            }


__all__ = [
    "DeviceManager",
    "PHASE5_PHASE",
    "HARDWARE_REQUIRED",
    "HARDWARE_REQUIRED_MESSAGE",
    "PORT_ROLES",
    "DEFAULT_PORT_ROLES",
    "ROLE_ALIASES",
    "normalize_port_role",
]
