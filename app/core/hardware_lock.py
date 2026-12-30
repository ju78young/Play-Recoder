"""Broadcast OS Hardware Lock — 실장비 자원 배타 잠금·임대(lease)·우선순위 보호 (v2.4.1).

설계 원칙 (Broadcast Resource OS)
---------------------------------
- **하나의 실장비 자원에는 하나의 소유자**: ``acquire`` 는 배타 잠금을 얻지
  못하면 fail-closed 로 ``RESOURCE_LOCKED`` 를 돌려주고 장비를 열지 않는다.
- **잠금 토큰(``lease_id``)**: 해제·갱신은 그 잠금을 받은 소유자와 토큰이 모두
  맞을 때만 된다. 다른 토큰으로는 남의 잠금을 풀 수 없다(``LEASE_MISMATCH``).
- **우선순위 보호**: PGM 출력 자원(P1)은 미리보기·보조 요청(P3/P4)이 살아 있는
  소유자에게서 빼앗지 못한다. 우선순위가 높은 요청도 살아 있는 잠금을 강제로
  가져가지 않는다(설계 문서 원칙 — 긴급 전환은 별도 승인 절차).
- **임대(lease) TTL**: TTL 이 있는 잠금은 만료 후 안전하게 회수(reclaim)된다.
  TTL 이 없는 잠금(장시간 유지 출력·녹화)은 정지·오류 정리 때 소유자가 토큰으로
  해제한다.
- **ResourceManager 연동**: 잠금을 얻으면 ``ResourceManager.reserve`` 로 같은
  예약 원장에 남기고, 해제/만료 때 함께 지운다.
- **모든 동작 기록**: 획득·해제·충돌·만료를 EventBus 로 발행하고 최근 이력을
  ``snapshot()`` 에 남긴다.
"""
from __future__ import annotations

import threading
import time
import uuid
from collections import deque

from .event_bus import (
    EVENT_RESOURCE_LOCK_ACQUIRED,
    EVENT_RESOURCE_LOCK_CONFLICT,
    EVENT_RESOURCE_LOCK_RELEASED,
    EVENT_RESOURCE_LEASE_EXPIRED,
    EventBus,
)

# 출력 우선순위 (설계 문서 P0~P4)
PRIORITY_EMERGENCY = 0      # P0 비상 송출 / 긴급 방송
PRIORITY_PGM = 1            # P1 메인 프로그램 송출
PRIORITY_RECORD = 2         # P2 방송 녹화 / 백업
PRIORITY_MONITORING = 3     # P3 스튜디오 모니터링 (PVW·멀티뷰·모니터)
PRIORITY_PREVIEW = 4        # P4 편집 / 테스트 / 미리보기

PRIORITY_LABELS = {
    PRIORITY_EMERGENCY: "P0 긴급 송출",
    PRIORITY_PGM: "P1 메인 송출",
    PRIORITY_RECORD: "P2 녹화/백업",
    PRIORITY_MONITORING: "P3 모니터링",
    PRIORITY_PREVIEW: "P4 미리보기/편집",
}

RESOURCE_LOCKED = "RESOURCE_LOCKED"
LEASE_MISMATCH = "LEASE_MISMATCH"

# PGM 전용 자원 이름 규칙 (역할 기반 자원 ID)
_PGM_RESOURCE_HINTS = ("pgm_out", "pgm_video", "pgm_audio", "role:pgm")


def priority_for_resource(resource):
    """자원 이름으로 기본 보호 우선순위를 정한다 (PGM 은 P1)."""
    r = str(resource or "").lower()
    return PRIORITY_PGM if any(h in r for h in _PGM_RESOURCE_HINTS) else PRIORITY_PREVIEW


def priority_label(priority):
    try:
        return PRIORITY_LABELS.get(int(priority), f"P{int(priority)}")
    except (TypeError, ValueError):
        return str(priority)


def _ok(reason="", **extra):
    out = {"ok": True, "reason": str(reason or "")}
    out.update(extra)
    return out


def _fail(code, reason="", **extra):
    out = {"ok": False, "code": str(code), "reason": str(reason or "")}
    out.update(extra)
    return out


class HardwareLockManager:
    """스레드 안전한 실장비 자원 잠금·임대 관리자."""

    name = "HardwareLockManager"

    def __init__(self, event_bus=None, *, resource_manager=None,
                 output_ownership=None, device_manager=None,
                 clock=time.monotonic):
        self.event_bus = event_bus
        if self.event_bus is None and resource_manager is not None:
            self.event_bus = getattr(resource_manager, "event_bus", None)
        if self.event_bus is None and output_ownership is not None:
            self.event_bus = getattr(output_ownership, "event_bus", None)
        self.resource_manager = resource_manager
        self.output_ownership = output_ownership
        self.device_manager = device_manager
        self.clock = clock if callable(clock) else time.monotonic
        self._lock = threading.RLock()
        self._leases = {}
        self._conflicts = deque(maxlen=128)
        self._released = deque(maxlen=128)
        self._expired = deque(maxlen=64)
        self._conflict_total = 0
        self._lease_seq = 0
        self._counters = {
            "acquired": 0,
            "renewed": 0,
            "released": 0,
            "expired": 0,
            "conflicts": 0,
            "lease_mismatch": 0,
            "acquire_many_rollbacks": 0,
        }
        if self.device_manager is not None:
            bind = getattr(self.device_manager, "bind_lock_manager", None)
            if callable(bind):
                bind(self)

    # ---- 공개 조회 --------------------------------------------------------
    def owner_of(self, resource):
        """현재 활성 잠금의 임대 정보(복사본). 없으면 None."""
        resource = str(resource or "")
        with self._lock:
            self._prune_expired_locked(self.clock())
            rec = self._leases.get(resource)
            return dict(rec) if rec is not None else None

    def is_locked(self, resource):
        return self.owner_of(resource) is not None

    def conflicts(self, limit=20):
        with self._lock:
            items = [dict(c) for c in self._conflicts]
        return items[-int(limit):] if limit else []

    def active_leases(self):
        now = self.clock()
        with self._lock:
            self._prune_expired_locked(now)
            out = {}
            for res, rec in self._leases.items():
                d = dict(rec)
                d["meta"] = dict(rec.get("meta") or {})
                d["remaining"] = (None if rec.get("expires_at") is None
                                  else max(0.0, round(rec["expires_at"] - now, 3)))
                out[res] = d
            return out

    # ---- 획득 -------------------------------------------------------------
    def _prune_expired_locked(self, now):
        reclaimed = []
        for resource in list(self._leases.keys()):
            rec = self._leases.get(resource)
            if rec is None:
                continue
            exp = rec.get("expires_at")
            if exp is None or exp > now:
                continue
            self._leases.pop(resource, None)
            if self.resource_manager is not None:
                try:
                    self.resource_manager.release(resource, rec["owner"])
                except Exception:
                    pass
            archived = dict(rec)
            archived["released_at"] = now
            archived["release_reason"] = "expired"
            self._expired.append(archived)
            self._released.append(dict(archived))
            self._counters["expired"] += 1
            reclaimed.append(archived)
            self._publish(
                EVENT_RESOURCE_LEASE_EXPIRED, "expired",
                resource=resource, owner=rec["owner"],
                lease_id=rec["lease_id"], priority=rec.get("priority"),
                expired_at=exp, reason="ttl_expired",
                item_id=rec.get("item_id", ""))
        return reclaimed

    def _conflict_locked(self, resource, requester, requester_priority,
                         existing, reason, code=RESOURCE_LOCKED,
                         message=""):
        existing_owner = existing.get("owner") if existing else None
        existing_priority = existing.get("priority") if existing else None
        lease_id = existing.get("lease_id") if existing else None
        if not message:
            if existing_owner:
                message = (f"RESOURCE_LOCKED: {resource} 자원은 "
                           f"{existing_owner} 이(가) 사용 중입니다 "
                           f"({reason}).")
            else:
                message = (f"RESOURCE_LOCKED: {resource} 자원은 "
                           f"{reason} 정책으로 {requester} 요청을 거부했습니다.")
        record = {
            "timestamp": self.clock(),
            "resource": str(resource),
            "requester": str(requester or ""),
            "requester_priority": requester_priority,
            "owner": existing_owner,
            "existing_owner": existing_owner,
            "existing_priority": existing_priority,
            "lease_id": lease_id,
            "reason": str(reason or ""),
            "code": str(code),
            "message": message,
        }
        self._conflicts.append(record)
        self._conflict_total += 1
        if code == RESOURCE_LOCKED:
            self._counters["conflicts"] += 1
        elif code == LEASE_MISMATCH:
            self._counters["lease_mismatch"] += 1
        self._publish(
            EVENT_RESOURCE_LOCK_CONFLICT, "blocked",
            resource=record["resource"], requester=record["requester"],
            requester_priority=requester_priority,
            owner=existing_owner, existing_owner=existing_owner,
            existing_priority=existing_priority,
            lease_id=lease_id, reason=record["reason"], code=record["code"],
            item_id="")
        return _fail(code, record["reason"], resource=str(resource),
                     owner=existing_owner, existing_owner=existing_owner,
                     requester=str(requester or ""),
                     requester_priority=requester_priority,
                     existing_priority=existing_priority,
                     lease_id=lease_id, message=message,
                     conflict=True)

    def _check_policy(self, resource, owner, priority, existing):
        """우선순위 정책 검사. 충돌 결과 dict 또는 None."""
        if existing is not None:
            if existing.get("owner") == owner:
                return None
            # 살아 있는 소유자의 잠금은 우선순위로도 빼앗지 않는다
            if (existing.get("priority") is not None
                    and priority > existing.get("priority")
                    and existing.get("priority") <= PRIORITY_PGM):
                return self._conflict_locked(
                    resource, owner, priority, existing, "priority_protected")
            return self._conflict_locked(
                resource, owner, priority, existing, "resource_locked")
        # 잠금이 없어도 PGM 전용 역할 자원은 낮은 우선순위가 열 수 없다
        if priority > PRIORITY_PGM and priority_for_resource(resource) == PRIORITY_PGM:
            return self._conflict_locked(
                resource, owner, priority, None, "priority_protected")
        return None

    def acquire(self, resource, owner, *, priority=PRIORITY_PREVIEW, ttl=None,
                engine="", item_id="", meta=None):
        """실장비 자원의 배타 잠금을 얻는다 (실패 시 RESOURCE_LOCKED)."""
        resource = str(resource or "").strip()
        owner = str(owner or "").strip()
        if not resource or not owner:
            return _fail("INVALID_REQUEST", "invalid_lock_request",
                         resource=resource, owner=owner,
                         message="잠금 요청에 자원과 소유자가 필요합니다.")
        try:
            priority = int(priority)
        except (TypeError, ValueError):
            priority = PRIORITY_PREVIEW
        if ttl is not None:
            try:
                ttl = float(ttl)
            except (TypeError, ValueError):
                ttl = None
            if ttl is not None and ttl <= 0:
                ttl = None
        now = self.clock()
        with self._lock:
            self._prune_expired_locked(now)
            existing = self._leases.get(resource)
            if existing is not None and existing["owner"] == owner:
                # 같은 소유자 재요청은 멱등 갱신(이미 받은 토큰 유지)
                existing["renewed_at"] = now
                existing["renew_count"] = int(existing.get("renew_count", 0)) + 1
                if ttl is not None:
                    existing["ttl"] = ttl
                    existing["expires_at"] = now + ttl
                    if self.resource_manager is not None:
                        self.resource_manager.reserve(
                            resource, owner, exclusive=True, ttl=ttl)
                if isinstance(meta, dict) and meta:
                    existing.setdefault("meta", {}).update(meta)
                if engine:
                    existing["engine"] = str(engine)
                self._counters["renewed"] += 1
                return _ok("already_owner", resource=resource, owner=owner,
                           lease_id=existing["lease_id"],
                           priority=existing["priority"],
                           expires_at=existing.get("expires_at"),
                           lease=dict(existing))
            conflict = self._check_policy(resource, owner, priority, existing)
            if conflict is not None:
                return conflict
            # ResourceManager 예약 원장과 동기화 (다른 코드가 직접 잡은 예약도 존중)
            if self.resource_manager is not None:
                rm_res = self.resource_manager.reserve(
                    resource, owner, amount=1.0, exclusive=True, ttl=ttl,
                    note=str((meta or {}).get("role", "") if isinstance(meta, dict) else ""))
                if not rm_res.get("ok"):
                    holder = (rm_res.get("holders") or [None])[0]
                    fake = ({"owner": holder, "priority": None, "lease_id": None}
                            if holder else None)
                    return self._conflict_locked(
                        resource, owner, priority, fake, "resource_busy")
            self._lease_seq += 1
            lease_id = uuid.uuid4().hex
            lease = {
                "resource": resource,
                "owner": owner,
                "lease_id": lease_id,
                "seq": self._lease_seq,
                "priority": priority,
                "priority_label": priority_label(priority),
                "engine": str(engine or ""),
                "item_id": str(item_id or ""),
                "meta": dict(meta or {}) if isinstance(meta, dict) else {},
                "acquired_at": now,
                "renewed_at": now,
                "renew_count": 0,
                "ttl": ttl,
                "expires_at": (now + ttl) if ttl is not None else None,
            }
            self._leases[resource] = lease
            self._counters["acquired"] += 1
            self._publish(
                EVENT_RESOURCE_LOCK_ACQUIRED, "locked",
                resource=resource, owner=owner, lease_id=lease_id,
                priority=priority, priority_label=lease["priority_label"],
                lease_engine=lease["engine"], item_id=lease["item_id"],
                ttl=ttl, expires_at=lease["expires_at"],
                role=lease["meta"].get("role", ""),
                device=lease["meta"].get("device", ""))
            return _ok("acquired", resource=resource, owner=owner,
                       lease_id=lease_id, priority=priority,
                       expires_at=lease["expires_at"], lease=dict(lease))

    def acquire_many(self, resources, owner, *, priority=PRIORITY_PREVIEW,
                     ttl=None, engine="", item_id="", meta=None):
        """여러 자원을 한 번에(전부 아니면 전무) 잠근다.

        반환: ``{"ok": True, "leases": {resource: {"lease_id", "owner", ...}},
        "lease_id": 대표 토큰(첫 자원)}`` — 실패하면 아무것도 잡지 않는다.
        """
        if isinstance(resources, str):
            resources = [resources]
        wanted = []
        for r in (resources or []):
            r = str(r or "").strip()
            if r and r not in wanted:
                wanted.append(r)
        owner = str(owner or "").strip()
        if not wanted or not owner:
            return _fail("INVALID_REQUEST", "invalid_lock_request",
                         resource=",".join(wanted), owner=owner,
                         message="잠금 요청에 자원과 소유자가 필요합니다.")
        try:
            priority = int(priority)
        except (TypeError, ValueError):
            priority = PRIORITY_PREVIEW
        if ttl is not None:
            try:
                ttl = float(ttl)
            except (TypeError, ValueError):
                ttl = None
            if ttl is not None and ttl <= 0:
                ttl = None
        now = self.clock()
        with self._lock:
            self._prune_expired_locked(now)
            # 1) 전부 잡을 수 있는지 먼저 검사 (부분 획득 방지)
            for res in wanted:
                existing = self._leases.get(res)
                if existing is not None and existing["owner"] == owner:
                    continue
                conflict = self._check_policy(res, owner, priority, existing)
                if conflict is not None:
                    return conflict
                if self.resource_manager is not None:
                    current = self.resource_manager.reservations(res)
                    others = [o for o in current if o != owner]
                    if others:
                        fake = {"owner": others[0], "priority": None, "lease_id": None}
                        return self._conflict_locked(
                            res, owner, priority, fake, "resource_busy")
            # 2) 실제 획득 (실패하면 이번에 새로 얻은 것만 롤백)
            got = {}
            newly = []
            for res in wanted:
                one = self.acquire(res, owner, priority=priority, ttl=ttl,
                                   engine=engine, item_id=item_id, meta=meta)
                if not one.get("ok"):
                    for r in newly:
                        self.release(r, owner=owner,
                                     lease_id=got[r]["lease_id"],
                                     reason="rollback")
                    self._counters["acquire_many_rollbacks"] += 1
                    return one
                got[res] = {"resource": res, "owner": owner,
                            "lease_id": one.get("lease_id"),
                            "priority": one.get("priority"),
                            "expires_at": one.get("expires_at")}
                if one.get("reason") == "acquired":
                    newly.append(res)
            first = got[wanted[0]]["lease_id"]
            return _ok("acquired", resources=list(wanted), leases=got,
                       lease_id=first, priority=priority)

    # ---- 갱신·해제·회수 ----------------------------------------------------
    def renew(self, resource, lease_id, ttl=None, owner=None):
        resource = str(resource or "")
        now = self.clock()
        with self._lock:
            self._prune_expired_locked(now)
            existing = self._leases.get(resource)
            if existing is None:
                return _fail(LEASE_MISMATCH, "no_active_lease",
                             resource=resource, lease_id=lease_id)
            if not lease_id or lease_id != existing["lease_id"] or (
                    owner is not None and str(owner) != existing["owner"]):
                return self._conflict_locked(
                    resource, owner or "", existing.get("priority"),
                    existing, "lease_token_mismatch", code=LEASE_MISMATCH)
            existing["renewed_at"] = now
            existing["renew_count"] = int(existing.get("renew_count", 0)) + 1
            if ttl is not None:
                try:
                    ttl = float(ttl)
                except (TypeError, ValueError):
                    ttl = existing.get("ttl")
                if ttl is not None and ttl > 0:
                    existing["ttl"] = ttl
                    existing["expires_at"] = now + ttl
                    if self.resource_manager is not None:
                        self.resource_manager.reserve(
                            resource, existing["owner"], exclusive=True, ttl=ttl)
            self._counters["renewed"] += 1
            return _ok("renewed", resource=resource, owner=existing["owner"],
                       lease_id=existing["lease_id"],
                       expires_at=existing.get("expires_at"),
                       lease=dict(existing))

    def release(self, resource, owner=None, lease_id=None, reason="released"):
        """소유자 + 토큰이 모두 맞을 때만 잠금을 푼다."""
        resource = str(resource or "")
        now = self.clock()
        with self._lock:
            self._prune_expired_locked(now)
            existing = self._leases.get(resource)
            if existing is None:
                return _ok("already_free", resource=resource)
            if (not lease_id or lease_id != existing["lease_id"]
                    or (owner is not None
                        and str(owner) != existing["owner"])):
                return self._conflict_locked(
                    resource, owner or "", existing.get("priority"),
                    existing, "lease_token_mismatch", code=LEASE_MISMATCH)
            self._leases.pop(resource, None)
            if self.resource_manager is not None:
                try:
                    self.resource_manager.release(resource, existing["owner"])
                except Exception:
                    pass
            archived = dict(existing)
            archived["released_at"] = now
            archived["release_reason"] = str(reason or "released")
            self._released.append(archived)
            self._counters["released"] += 1
            self._publish(
                EVENT_RESOURCE_LOCK_RELEASED, "released",
                resource=resource, owner=existing["owner"],
                lease_id=existing["lease_id"], priority=existing.get("priority"),
                reason=archived["release_reason"],
                item_id=existing.get("item_id", ""))
            return _ok("released", resource=resource, owner=existing["owner"],
                       lease_id=existing["lease_id"])

    def reclaim_expired(self, now=None):
        """만료된 임대를 회수하고 회수 목록을 돌려준다 (강제/지연 회수)."""
        at = self.clock() if now is None else float(now)
        with self._lock:
            return [dict(r) for r in self._prune_expired_locked(at)]

    # ---- 스냅샷 -----------------------------------------------------------
    def _publish(self, event, state, **fields):
        if self.event_bus is None:
            return None
        item_id = str(fields.pop("item_id", "") or "")
        return self.event_bus.publish(
            event, engine="hardware_lock", state=state, item_id=item_id,
            **fields)

    def snapshot(self, limit=20):
        now = self.clock()
        with self._lock:
            self._prune_expired_locked(now)
            active = {}
            for res, rec in self._leases.items():
                d = dict(rec)
                d["meta"] = dict(rec.get("meta") or {})
                d["remaining"] = (None if rec.get("expires_at") is None
                                  else max(0.0, round(rec["expires_at"] - now, 3)))
                active[res] = d
            conflicts = [dict(c) for c in self._conflicts]
            if limit:
                conflicts = conflicts[-int(limit):]
            released = [dict(r) for r in self._released]
            expired = [dict(r) for r in self._expired]
            return {
                "name": self.name,
                "clock": "time.monotonic",
                "active": active,
                "active_count": len(active),
                # 설계 문서 호환 별칭 — 활성 소유자 목록
                "owners": {res: rec["owner"] for res, rec in active.items()},
                "conflicts": conflicts,
                "conflict_count": self._conflict_total,
                "released": released[-20:],
                "expired": expired[-20:],
                "counters": dict(self._counters),
            }


__all__ = [
    "HardwareLockManager",
    "RESOURCE_LOCKED",
    "LEASE_MISMATCH",
    "PRIORITY_EMERGENCY",
    "PRIORITY_PGM",
    "PRIORITY_RECORD",
    "PRIORITY_MONITORING",
    "PRIORITY_PREVIEW",
    "PRIORITY_LABELS",
    "priority_for_resource",
    "priority_label",
]
