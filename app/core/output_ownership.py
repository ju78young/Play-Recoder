"""Broadcast OS Output Ownership — 출력 소유권 단일 관리자 (Phase 2).

출력 소유권 구조
----------------
- **PGM Video**: 활성 소유자 정확히 1개.
- **PGM Audio**: 활성 소유자 정확히 1개 (비디오와 독립적으로 관리).
- **PVW**: 독립 모니터링 채널. PVW 의 획득·해제는 PGM 상태를 임의로 바꾸지
  못하며, PVW 엔진(preview)은 PGM 채널을 요청할 수 없다.
- **REC / STREAM**: PGM 을 소유하지 않는다. 승인된 출력 경로
  (``record_input``/``stream_output`` 또는 PGM 복제 탭)을 가진 소비자로만
  등록·검증된다.

7단계 출력 전환 규칙 (``acquire``)
--------------------------------
1. 신규 요청 기록
2. 기존 소유자 확인
3. 신규 준비 (``prepare_output`` 콜백)
4. **기존 소유자 종료/해제 확인** — 기존 소유자가 아직 살아 있으면
   신규 소유권 부여를 차단한다(fail-closed).
5. 신규 소유권 할당
6. 정상 확인 (``confirm_output`` 콜백)
7. 이벤트 발행 (``OUTPUT_OWNER_CHANGED`` / ``OUTPUT_TRANSITION_BLOCKED``)

모든 이벤트는 EventBus 규칙(``engine``, ``state``, ``item_id``,
단조 시계 ``timestamp``)을 따른다.
"""
from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from enum import Enum

from .event_bus import (
    EVENT_CONSUMER_REGISTERED,
    EVENT_OUTPUT_CONFIRM_FAILED,
    EVENT_OUTPUT_OWNER_CHANGED,
    EVENT_OUTPUT_RELEASED,
    EVENT_OUTPUT_TRANSITION_BLOCKED,
    EventBus,
)


class OutputChannel(str, Enum):
    PGM_VIDEO = "pgm_video"
    PGM_AUDIO = "pgm_audio"
    PVW_VIDEO = "pvw_video"
    PVW_AUDIO = "pvw_audio"


PGM_CHANNELS = frozenset({OutputChannel.PGM_VIDEO, OutputChannel.PGM_AUDIO})
PVW_CHANNELS = frozenset({OutputChannel.PVW_VIDEO, OutputChannel.PVW_AUDIO})
ALL_CHANNELS = tuple(OutputChannel)

# PVW(미리보기) 쪽으로 간주하는 엔진/소비자 이름
PREVIEW_ENGINES = frozenset({"pvw", "preview", "preview_engine", "monitor_pvw"})
PREVIEW_PREFIXES = ("pvw", "preview")

# REC / STREAM 은 소유자가 아니라 승인된 경로의 소비자다
CONSUMER_KINDS = ("recording", "streaming")
APPROVED_CONSUMER_PATHS = {
    "recording": frozenset({"record_input", "pgm_video", "pgm_audio"}),
    "streaming": frozenset({"stream_output", "pgm_video", "pgm_audio"}),
}
# PGM 채널을 구독(탭)할 때 요구되는 승인 경로
TAP_PATH_FOR_CHANNEL = {
    OutputChannel.PGM_VIDEO: "pgm_video",
    OutputChannel.PGM_AUDIO: "pgm_audio",
}

TRANSITION_STEPS = (
    "request",
    "check_existing",
    "prepare_new",
    "confirm_old_released",
    "assign",
    "confirm_output",
    "publish_event",
)


def _now():
    return time.monotonic()


def _result(ok, reason="", **extra):
    out = {"ok": bool(ok), "reason": reason}
    out.update(extra)
    return out


class OutputOwnership:
    """스레드 안전한 출력 소유권 관리자.

    Parameters
    ----------
    event_bus : EventBus | None
        공유 이벤트 버스.
    prepare_output : callable(claim, context) -> bool|None
        3단계: 신규 출력 준비 콜백. ``None`` 은 성공으로 본다.
    release_existing : callable(claim, context) -> bool | (bool, reason) | dict
        4단계: 기존 소유자 종료/해제 확인 콜백. 콜백 안에서
        ``ownership.release(channel, old_owner_id)`` 를 호출하거나, 기존 소유자가
        끝났음을 True 로 확인해 준다. **콜백이 없으면** 기존 소유자를 직접
        :meth:`release` 로 해제한 뒤에만 신규 소유권을 받을 수 있다.
    confirm_output : callable(claim, context) -> bool | (bool, reason) | dict
        6단계: 신규 소유권 정상 확인 콜백. 없으면 할당 자체를 정상으로 본다.
    """

    def __init__(self, event_bus=None, *, prepare_output=None,
                 release_existing=None, confirm_output=None):
        self.event_bus = event_bus if event_bus is not None else EventBus()
        self._lock = threading.RLock()
        self._owners = {}
        self._consumers = {}
        self._released = deque(maxlen=64)
        self._transitions = deque(maxlen=128)
        self._next_transition = 1
        self._prepare_output = prepare_output
        self._release_existing = release_existing
        self._confirm_output = confirm_output

    def configure(self, **callbacks):
        with self._lock:
            for name in ("prepare_output", "release_existing", "confirm_output"):
                if name in callbacks:
                    fn = callbacks[name]
                    if fn is not None and not callable(fn):
                        raise TypeError(f"{name} must be callable or None")
                    setattr(self, "_" + name, fn)

    # ---- 조회 -----------------------------------------------------------
    @staticmethod
    def _coerce_channel(channel):
        if isinstance(channel, OutputChannel):
            return channel
        try:
            return OutputChannel(str(channel).lower())
        except ValueError:
            return None

    @staticmethod
    def _is_preview_side(consumer_id, engine):
        eng = str(engine or "").strip().lower()
        cid = str(consumer_id or "").strip().lower()
        if eng in PREVIEW_ENGINES:
            return True
        return any(cid.startswith(p) for p in PREVIEW_PREFIXES)

    def owner(self, channel):
        ch = self._coerce_channel(channel)
        if ch is None:
            return None
        with self._lock:
            rec = self._owners.get(ch)
            return dict(rec) if rec is not None else None

    def owners(self):
        with self._lock:
            return {ch.value: (dict(self._owners[ch]) if ch in self._owners else None)
                    for ch in ALL_CHANNELS}

    def consumers(self):
        with self._lock:
            return {cid: dict(c) for cid, c in self._consumers.items()}

    def recent_transitions(self, limit=20):
        with self._lock:
            items = [dict(t) for t in self._transitions]
        return items[-int(limit):] if limit else []

    # ---- 7단계 출력 전환 -------------------------------------------------
    def acquire(self, channel, consumer_id, engine="", item_id="",
                request_id="", generation=None):
        """출력 채널 소유권을 요청한다(7단계 전환 규칙)."""
        ch = self._coerce_channel(channel)
        if ch is None:
            return _result(False, "invalid_channel")
        consumer_id = str(consumer_id or "").strip()
        if not consumer_id:
            return _result(False, "consumer_required")
        request_id = str(request_id or uuid.uuid4().hex)
        engine = str(engine or "")
        with self._lock:
            tid = self._next_transition
            self._next_transition += 1
            record = {
                "id": tid,
                "channel": ch.value,
                "consumer_id": consumer_id,
                "engine": engine,
                "item_id": str(item_id or ""),
                "request_id": request_id,
                "generation": generation,
                "started_at": _now(),
                "steps": [],
                "ok": False,
                "reason": "",
            }
            self._transitions.append(record)

            def step(name):
                record["steps"].append(name)

            # 1) 신규 요청 기록
            step("request")

            # PVW 는 PGM 을 임의로 바꿀 수 없다
            if ch in PGM_CHANNELS and self._is_preview_side(consumer_id, engine):
                return self._blocked(record, "pvw_cannot_change_pgm",
                                     ch, engine, item_id, request_id,
                                     generation, publish=True)
            # REC/STREAM 소비자는 PGM 소유자가 될 수 없다
            registered = self._consumers.get(consumer_id)
            if registered is not None and registered.get("kind") in CONSUMER_KINDS:
                return self._blocked(record, "consumer_not_owner",
                                     ch, engine, item_id, request_id,
                                     generation, publish=True)

            # 2) 기존 소유자 확인
            step("check_existing")
            existing = self._owners.get(ch)
            if existing is not None and existing["consumer_id"] == consumer_id:
                # 같은 소유자의 재요청은 idempotent
                record["ok"] = True
                record["reason"] = "already_owner"
                record["finished_at"] = _now()
                return _result(True, "already_owner", owner=dict(existing),
                               channel=ch.value, transition_id=tid)

            claim = {
                "channel": ch.value,
                "consumer_id": consumer_id,
                "engine": engine,
                "item_id": str(item_id or ""),
                "request_id": request_id,
                "generation": generation,
                "state": "pending",
                "acquired_at": None,
            }
            ctx = {
                "channel": ch,
                "claim": dict(claim),
                "existing": dict(existing) if existing is not None else None,
                "request_id": request_id,
                "generation": generation,
                "transition_id": tid,
            }

            # 3) 신규 준비
            step("prepare_new")
            if self._prepare_output is not None:
                ok, reason = self._check(self._prepare_output,
                                         dict(claim), dict(ctx))
                if not ok:
                    return self._blocked(record, reason or "prepare_failed",
                                         ch, engine, item_id, request_id,
                                         generation, publish=True)

            # 4) 기존 소유자 종료/해제 확인
            step("confirm_old_released")
            if existing is not None:
                confirmed = False
                if self._release_existing is not None:
                    try:
                        res = self._release_existing(dict(existing), dict(ctx))
                    except Exception as exc:
                        return self._blocked(record,
                                             f"release_callback_error: {exc}",
                                             ch, engine, item_id, request_id,
                                             generation, publish=True)
                    confirmed, _reason = self._as_bool(res)
                # 콜백이 직접 release() 했거나, 끝났음을 확인해 준 경우만 허용
                still = self._owners.get(ch)
                if still is not None and still["consumer_id"] == existing["consumer_id"]:
                    if confirmed:
                        self._archive_release(still, reason="replaced")
                        self._owners.pop(ch, None)
                        self._publish(EVENT_OUTPUT_RELEASED,
                                      state="released", channel=ch.value,
                                      consumer_id=still["consumer_id"],
                                      engine=still.get("engine", ""),
                                      item_id=still.get("item_id", ""),
                                      request_id=request_id,
                                      generation=generation, reason="replaced")
                    else:
                        return self._blocked(record,
                                             "existing_owner_not_released",
                                             ch, engine, item_id, request_id,
                                             generation, publish=True)
                # 여기서 기존 소유자는 해제/종료 확인됨

            # 5) 신규 소유권 할당
            step("assign")
            claim["state"] = "pending_confirm"
            claim["acquired_at"] = _now()
            self._owners[ch] = dict(claim)

            # 6) 정상 확인
            step("confirm_output")
            if self._confirm_output is not None:
                try:
                    res = self._confirm_output(dict(claim), dict(ctx))
                except Exception as exc:
                    res = (False, f"confirm_callback_error: {exc}")
                ok, reason = self._as_bool(res)
                if not ok:
                    # 롤백: 할당 직전 소유자는 이미 종료 확인된 상태다
                    self._owners.pop(ch, None)
                    record["reason"] = reason or "output_confirm_failed"
                    record["finished_at"] = _now()
                    self._publish(EVENT_OUTPUT_CONFIRM_FAILED,
                                  state="blocked", channel=ch.value,
                                  consumer_id=consumer_id, engine=engine,
                                  item_id=str(item_id or ""),
                                  request_id=request_id,
                                  generation=generation,
                                  reason=record["reason"])
                    return _result(False, record["reason"], channel=ch.value,
                                   transition_id=tid)

            # 활성화
            claim["state"] = "active"
            claim["confirmed_at"] = _now()
            self._owners[ch] = dict(claim)

            # 7) 이벤트 발행
            step("publish_event")
            now = _now()
            previous = (dict(existing) if existing is not None else None)
            record["ok"] = True
            record["reason"] = "acquired"
            record["finished_at"] = now
            self._publish(EVENT_OUTPUT_OWNER_CHANGED,
                          state="active", channel=ch.value,
                          consumer_id=consumer_id, engine=engine,
                          item_id=str(item_id or ""), request_id=request_id,
                          generation=generation,
                          previous_owner=(previous["consumer_id"]
                                          if previous else None),
                          owner=dict(claim))
            return _result(True, "acquired", owner=dict(claim),
                           channel=ch.value, transition_id=tid,
                           previous_owner=(previous["consumer_id"]
                                           if previous else None))

    def release(self, channel, consumer_id, reason="released"):
        """소유자가 자기 채널을 해제한다. 소유자가 아니면 실패."""
        ch = self._coerce_channel(channel)
        if ch is None:
            return _result(False, "invalid_channel")
        with self._lock:
            owner_rec = self._owners.get(ch)
            if owner_rec is None:
                return _result(True, "already_free", channel=ch.value)
            if owner_rec["consumer_id"] != consumer_id:
                return _result(False, "not_owner", channel=ch.value,
                               owner=owner_rec["consumer_id"])
            self._owners.pop(ch, None)
            self._archive_release(owner_rec, reason=reason)
            self._publish(EVENT_OUTPUT_RELEASED, state="released",
                          channel=ch.value,
                          consumer_id=owner_rec["consumer_id"],
                          engine=owner_rec.get("engine", ""),
                          item_id=owner_rec.get("item_id", ""),
                          request_id=owner_rec.get("request_id", ""),
                          generation=owner_rec.get("generation"),
                          reason=reason)
            return _result(True, reason, channel=ch.value)

    def _archive_release(self, owner_rec, reason=""):
        rec = dict(owner_rec)
        rec["released_at"] = _now()
        rec["release_reason"] = reason
        self._released.append(rec)

    # ---- REC / STREAM 승인 소비자 ----------------------------------------
    def register_consumer(self, consumer_id, kind, approved_path, engine=""):
        """승인된 출력 경로 소비자(REC/STREAM)를 등록·검증한다."""
        consumer_id = str(consumer_id or "").strip()
        kind = str(kind or "").strip().lower()
        approved_path = str(approved_path or "").strip().lower()
        if not consumer_id:
            return _result(False, "consumer_required")
        if kind not in CONSUMER_KINDS:
            return _result(False, "invalid_consumer_kind")
        if approved_path not in APPROVED_CONSUMER_PATHS[kind]:
            return _result(False, "unapproved_output_path", kind=kind,
                           approved_path=approved_path)
        with self._lock:
            existing = self._consumers.get(consumer_id)
            if existing is not None and (existing["kind"] != kind
                                         or existing["approved_path"] != approved_path):
                return _result(False, "consumer_conflict")
            record = {
                "consumer_id": consumer_id,
                "kind": kind,
                "approved_path": approved_path,
                "engine": str(engine or ""),
                "registered_at": _now(),
            }
            self._consumers[consumer_id] = record
            if existing is None:
                self._publish(EVENT_CONSUMER_REGISTERED, state="registered",
                              engine=str(engine or "core"),
                              item_id="", consumer_id=consumer_id, kind=kind,
                              approved_path=approved_path)
            return _result(True, "registered", consumer=dict(record))

    def unregister_consumer(self, consumer_id):
        with self._lock:
            return self._consumers.pop(str(consumer_id), None) is not None

    def validate_consumer(self, consumer_id, channel=None):
        """소비자 등록·승인 경로·채널 적합성을 검증한다."""
        with self._lock:
            rec = self._consumers.get(str(consumer_id))
            if rec is None:
                return False
            if channel is None:
                return True
            ch = self._coerce_channel(channel)
            if ch is None:
                return False
            if ch in PGM_CHANNELS:
                return rec["approved_path"] == TAP_PATH_FOR_CHANNEL[ch]
            return False

    # 별칭
    def can_consume(self, consumer_id, channel):
        return self.validate_consumer(consumer_id, channel)

    # ---- 내부 도우미 -----------------------------------------------------
    @staticmethod
    def _as_bool(result):
        if result is None:
            return False, ""
        if isinstance(result, dict):
            return bool(result.get("ok", False)), str(result.get("reason") or "")
        if isinstance(result, tuple):
            ok = bool(result[0]) if result else False
            reason = str(result[1]) if len(result) > 1 and result[1] else ""
            return ok, reason
        return bool(result), ""

    @classmethod
    def _check(cls, fn, claim, ctx):
        try:
            res = fn(claim, ctx)
        except Exception as exc:
            return False, f"callback_error: {exc}"
        ok, reason = cls._as_bool(res)
        return ok, reason

    def _blocked(self, record, reason, ch, engine, item_id, request_id,
                 generation, publish=True):
        record["ok"] = False
        record["reason"] = reason
        record["finished_at"] = _now()
        if publish:
            self._publish(EVENT_OUTPUT_TRANSITION_BLOCKED, state="blocked",
                          channel=ch.value, consumer_id=record["consumer_id"],
                          engine=engine, item_id=str(item_id or ""),
                          request_id=request_id, generation=generation,
                          reason=reason)
        return _result(False, reason, channel=ch.value,
                       transition_id=record["id"])

    def _publish(self, event, **fields):
        if self.event_bus is None:
            return None
        fields.setdefault("engine", "core")
        fields.setdefault("item_id", "")
        return self.event_bus.publish(
            event, engine=fields.pop("engine"), state=fields.pop("state", ""),
            item_id=fields.pop("item_id", ""), **fields)

    # ---- 스냅샷 ---------------------------------------------------------
    def snapshot(self):
        with self._lock:
            return {
                "owners": self.owners(),
                "pgm_video": (dict(self._owners[OutputChannel.PGM_VIDEO])
                              if OutputChannel.PGM_VIDEO in self._owners else None),
                "pgm_audio": (dict(self._owners[OutputChannel.PGM_AUDIO])
                              if OutputChannel.PGM_AUDIO in self._owners else None),
                "pvw_video": (dict(self._owners[OutputChannel.PVW_VIDEO])
                              if OutputChannel.PVW_VIDEO in self._owners else None),
                "pvw_audio": (dict(self._owners[OutputChannel.PVW_AUDIO])
                              if OutputChannel.PVW_AUDIO in self._owners else None),
                "consumers": self.consumers(),
                "released": [dict(r) for r in self._released],
                "recent_transitions": self.recent_transitions(limit=20),
            }


__all__ = [
    "OutputOwnership",
    "OutputChannel",
    "PGM_CHANNELS",
    "PVW_CHANNELS",
    "ALL_CHANNELS",
    "CONSUMER_KINDS",
    "APPROVED_CONSUMER_PATHS",
    "TRANSITION_STEPS",
]
