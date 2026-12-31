"""Broadcast OS Event Bus — 엔진 간 공통 이벤트 통신과 이력 링버퍼.

설계 규칙
---------
1. 엔진끼리 서로의 내부 함수를 직접 호출하지 않고, 공통 이벤트로 상태를 알린다.
2. 이벤트 페이로드는 최소한 다음 키를 갖는다::

       {"event": str, "engine": str, "state": str, "item_id": str,
        "timestamp": float}

   ``timestamp`` 는 반드시 단조 증가 시계(``time.monotonic()``)다. 월클락
   (``time.time()``/``datetime.now()``)은 순서·지연 계산에 쓰지 않는다.
   표시용 ISO 시각이 필요하면 별도 필드(``iso_time``)로만 싣는다.
3. 구독자 하나가 예외를 내도 다른 구독자·엔진·송출에 영향을 주지 않는다
   (구독자 예외 격리).
4. 최근 이벤트는 크기 제한 링버퍼에 남겨 디버그·모니터링에 쓴다.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime, timezone

# 표준 이벤트 이름 (오타 방지·문서화용)
EVENT_COMMAND_RECEIVED = "COMMAND_RECEIVED"
EVENT_COMMAND_REJECTED = "COMMAND_REJECTED"
EVENT_COMMAND_IGNORED = "COMMAND_IGNORED"
EVENT_COMMAND_FAILED = "COMMAND_FAILED"
EVENT_COMMAND_COMPLETED = "COMMAND_COMPLETED"
EVENT_STATE_CHANGED = "STATE_CHANGED"
EVENT_OUTPUT_OWNER_CHANGED = "OUTPUT_OWNER_CHANGED"
EVENT_OUTPUT_RELEASED = "OUTPUT_RELEASED"
EVENT_OUTPUT_TRANSITION_BLOCKED = "OUTPUT_TRANSITION_BLOCKED"
EVENT_OUTPUT_CONFIRM_FAILED = "OUTPUT_CONFIRM_FAILED"
EVENT_CONSUMER_REGISTERED = "CONSUMER_REGISTERED"
EVENT_RESOURCE_WARNING = "RESOURCE_WARNING"
EVENT_GPU_FALLBACK_RECOMMENDED = "RESOURCE_GPU_FALLBACK_RECOMMENDED"
# v2.4.1: 실장비 자원 잠금·임대·충돌 (HardwareLockManager)
EVENT_RESOURCE_LOCK_ACQUIRED = "RESOURCE_LOCK_ACQUIRED"
EVENT_RESOURCE_LOCK_RELEASED = "RESOURCE_LOCK_RELEASED"
EVENT_RESOURCE_LOCK_CONFLICT = "RESOURCE_LOCK_CONFLICT"
EVENT_RESOURCE_LEASE_EXPIRED = "RESOURCE_LEASE_EXPIRED"

REQUIRED_FIELDS = ("event", "engine", "state", "item_id", "timestamp")


def _value_of(value):
    """Enum 이면 값(str)으로, 아니면 str 로 정규화한다."""
    if value is None:
        return ""
    return str(getattr(value, "value", value))


def _wall_iso():
    """표시 전용 월클락 ISO 시각. 순서·지연 계산에는 쓰지 않는다."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class EventBus:
    """스레드 안전한 발행/구독 버스 + 이력 링버퍼."""

    def __init__(self, history_size=256):
        self._lock = threading.RLock()
        self._subscribers = {}
        self._next_token = 1
        self._history = deque(maxlen=max(1, int(history_size)))
        self._subscriber_errors = deque(maxlen=64)
        self._seq = 0
        self._published = 0

    # ---- 구독 -----------------------------------------------------------
    def subscribe(self, handler, event=None):
        """구독자 등록. ``event=None`` 또는 ``"*"`` 는 모든 이벤트.

        ``event`` 에 문자열 목록/튜플을 주면 그 중 하나일 때만 받는다.
        반환값은 :meth:`unsubscribe` 에 넘기는 토큰이다.
        """
        if not callable(handler):
            raise TypeError("EventBus.subscribe handler must be callable")
        if event is None or event == "*":
            wanted = None
        elif isinstance(event, str):
            wanted = frozenset({event})
        else:
            wanted = frozenset(str(e) for e in event)
        with self._lock:
            token = self._next_token
            self._next_token += 1
            self._subscribers[token] = (handler, wanted)
            return token

    def unsubscribe(self, token):
        with self._lock:
            return self._subscribers.pop(token, None) is not None

    def subscriber_count(self, event=None):
        with self._lock:
            if event is None:
                return len(self._subscribers)
            return sum(1 for _handler, wanted in self._subscribers.values()
                       if wanted is None or event in wanted)

    # ---- 발행 -----------------------------------------------------------
    def publish(self, event, engine="", state="", item_id="", timestamp=None, **fields):
        """이벤트를 발행하고, 정규화된 페이로드 복사본을 돌려준다.

        ``event`` 는 이벤트 이름(str) 또는 이미 만들어진 페이로드 dict/Event 다.
        ``timestamp`` 를 지정하지 않으면 ``time.monotonic()`` 을 쓴다.
        """
        if isinstance(event, dict):
            payload = dict(event)
            payload.update({k: v for k, v in fields.items() if k not in payload})
        else:
            name = getattr(event, "value", event)
            payload = dict(fields)
            payload["event"] = str(name)
            payload["engine"] = engine
            payload["state"] = state
            payload["item_id"] = item_id
            if timestamp is not None:
                payload["timestamp"] = timestamp
        payload["event"] = str(payload.get("event", ""))
        payload["engine"] = _value_of(payload.get("engine", ""))
        payload["state"] = _value_of(payload.get("state", ""))
        payload["item_id"] = _value_of(payload.get("item_id", ""))
        payload.setdefault("iso_time", _wall_iso())  # 표시 전용 별도 필드
        if "request_id" in payload and payload["request_id"] is None:
            payload["request_id"] = ""

        with self._lock:
            self._seq += 1
            self._published += 1
            # v2.4.2: 타임스탬프 부여를 이력 추가와 같은 잠금 안에서 한다.
            # 잠금 밖에서 시각을 찍으면 스레드 간에 순서가 뒤바뀌어
            # 이력의 시각이 단조 증가하지 않을 수 있었다(test_concurrent_publish_thread_safe).
            ts = payload.get("timestamp")
            if ts is None:
                ts = time.monotonic()
            payload["timestamp"] = float(ts)  # 단조 증가 시계(또는 호출자 지정)
            payload["seq"] = self._seq
            stored = dict(payload)
            self._history.append(stored)
            targets = [(tok, h, w) for tok, (h, w) in self._subscribers.items()
                       if w is None or payload["event"] in w]

        for token, handler, _wanted in targets:
            try:
                handler(dict(payload))
            except Exception as exc:  # 구독자 예외 격리
                with self._lock:
                    self._subscriber_errors.append({
                        "token": token,
                        "event": payload["event"],
                        "error": repr(exc),
                        "timestamp": time.monotonic(),
                    })
        return dict(payload)

    # ---- 이력·조회 ------------------------------------------------------
    def history(self, limit=None, event=None):
        """오래된 순으로 이벤트 복사본 목록을 돌려준다."""
        with self._lock:
            items = [dict(e) for e in self._history
                     if event is None or e.get("event") == event]
        if limit is not None and limit >= 0:
            items = items[-int(limit):] if limit else []
        return items

    def recent(self, limit=20):
        return self.history(limit=limit)

    def subscriber_errors(self):
        with self._lock:
            return [dict(e) for e in self._subscriber_errors]

    def clear_history(self):
        with self._lock:
            self._history.clear()
            self._subscriber_errors.clear()

    def stats(self):
        with self._lock:
            return {
                "published": self._published,
                "seq": self._seq,
                "subscribers": len(self._subscribers),
                "history_len": len(self._history),
                "history_maxlen": self._history.maxlen,
                "subscriber_errors": len(self._subscriber_errors),
            }

    def snapshot(self, limit=20):
        return {
            **self.stats(),
            "history": self.history(limit=limit),
        }


__all__ = [
    "EventBus",
    "EVENT_COMMAND_RECEIVED",
    "EVENT_COMMAND_REJECTED",
    "EVENT_COMMAND_IGNORED",
    "EVENT_COMMAND_FAILED",
    "EVENT_COMMAND_COMPLETED",
    "EVENT_STATE_CHANGED",
    "EVENT_OUTPUT_OWNER_CHANGED",
    "EVENT_OUTPUT_RELEASED",
    "EVENT_OUTPUT_TRANSITION_BLOCKED",
    "EVENT_OUTPUT_CONFIRM_FAILED",
    "EVENT_CONSUMER_REGISTERED",
    "EVENT_RESOURCE_WARNING",
    "EVENT_GPU_FALLBACK_RECOMMENDED",
    "EVENT_RESOURCE_LOCK_ACQUIRED",
    "EVENT_RESOURCE_LOCK_RELEASED",
    "EVENT_RESOURCE_LOCK_CONFLICT",
    "EVENT_RESOURCE_LEASE_EXPIRED",
    "REQUIRED_FIELDS",
]
