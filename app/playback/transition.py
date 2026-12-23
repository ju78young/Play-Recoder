"""Transition Manager — 항목 끝 전환 규칙·뉴스 정책 통합 (Phase 3).

기존 ``ProgramPlayer._advance`` 의 규칙(반복·Hold·연속)을 정책화하고, 뉴스
큐시트 항목 정책(``news_cue``)을 같은 전환 판단 안에 통합한다. 뉴스 전용
재생 엔진은 만들지 않는다.

전환 동작(``action``)
---------------------
- ``loop_same``    : 같은 항목을 처음부터 반복(항목 loop / 전체 한 파일 반복)
- ``auto_next``    : 다음 항목을 바로 이어서 재생(PVW 에 준비돼 있으면 슬롯 교체)
- ``standby_next`` : 다음 항목 첫 화면을 PGM 에 올려 대기(운영자 ▶ 재생 대기)
- ``hold_wait``    : 수동 넘김 ON — 끝 화면을 잡고 운영자 [다음 아이템 스탠바이] 대기
- ``news_standby`` : 뉴스 큐시트 — 다음 항목을 PVW 에만 큐잉하고 운영자 TAKE 대기
- ``end_hold``     : 다음 항목 없음 — 마지막 화면을 잡고 멈춤(``end-hold``)
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from ..core.event_bus import EventBus
from .playlist import (
    POLICY_AUTO_NEXT,
    POLICY_HOLD,
    POLICY_LOOP,
    POLICY_NEWS_CUE,
    coerce_policy,
    policy_from_item,
)

EVENT_TRANSITION_DECIDED = "TRANSITION_DECIDED"

TRANSITION_ACTIONS = (
    "loop_same",
    "auto_next",
    "standby_next",
    "hold_wait",
    "news_standby",
    "end_hold",
)


@dataclass(frozen=True)
class TransitionDecision:
    """항목 끝 전환 판단 결과."""

    policy: str
    action: str
    current_index: int
    next_index: int | None
    needs_operator: bool
    swap_from_pvw: bool
    loop_mode: str
    reason: str
    manual_hold: bool = False

    def to_dict(self):
        return {
            "policy": self.policy,
            "action": self.action,
            "current_index": self.current_index,
            "next_index": self.next_index,
            "needs_operator": self.needs_operator,
            "swap_from_pvw": self.swap_from_pvw,
            "loop_mode": self.loop_mode,
            "reason": self.reason,
            "manual_hold": self.manual_hold,
        }


class TransitionManager:
    """HOLD·연속 재생 전환 규칙과 뉴스 항목별 전환 정책을 계산한다."""

    def __init__(self, event_bus=None, playlist=None):
        self.event_bus = event_bus if event_bus is not None else EventBus()
        self.playlist = playlist
        self.lock = threading.RLock()
        self._last = None
        self._counters = {"decided": 0}

    def set_playlist(self, playlist):
        with self.lock:
            self.playlist = playlist

    def decide(self, *, current_index, item=None, loop_mode="off",
               manual_hold=False, pvw_index=-1, pvw_ready=False,
               next_index=None, policy=None, publish=True):
        """항목 끝(또는 전환 시점)에 어떻게 할지 판단한다.

        Parameters
        ----------
        current_index : 현재 항목 번호
        item : 현재 항목 dict(없으면 playlist 에서 읽는다)
        loop_mode : 전체 루프 모드 ``off`` / ``all`` / ``one``
        manual_hold : 수동 넘김 설정(True 면 Hold 항목에서 끝 화면 유지)
        pvw_index, pvw_ready : PVW 에 준비된 항목과 준비 여부
        next_index : 다음 항목을 호출자가 지정할 때(없으면 playlist 탐색)
        policy : 항목 정책을 호출자가 강제 지정할 때
        """
        playlist = self.playlist
        with self.lock:
            if item is None and playlist is not None and current_index is not None:
                item = playlist.get(current_index)
            if policy is not None:
                pol = coerce_policy(policy) or POLICY_HOLD
            elif item is not None:
                pol = coerce_policy(item.get("item_policy")) \
                    or policy_from_item(item)
            elif playlist is not None and current_index is not None:
                pol = playlist.policy(current_index)
            else:
                pol = POLICY_HOLD

            nxt = next_index
            if nxt is None and playlist is not None and current_index is not None:
                nxt = playlist.wrap_next(current_index, loop_mode)
            nxt = int(nxt) if nxt is not None else None
            swap = bool(pvw_ready and pvw_index is not None
                        and pvw_index >= 0 and nxt is not None
                        and int(pvw_index) == nxt)

            if loop_mode == "one" or pol == POLICY_LOOP:
                decision = TransitionDecision(
                    policy=pol, action="loop_same",
                    current_index=int(current_index), next_index=int(current_index),
                    needs_operator=False, swap_from_pvw=False,
                    loop_mode=str(loop_mode), reason="loop",
                    manual_hold=bool(manual_hold))
            elif nxt is None:
                decision = TransitionDecision(
                    policy=pol, action="end_hold",
                    current_index=int(current_index), next_index=None,
                    needs_operator=False, swap_from_pvw=False,
                    loop_mode=str(loop_mode), reason="no_next",
                    manual_hold=bool(manual_hold))
            elif pol == POLICY_AUTO_NEXT:
                decision = TransitionDecision(
                    policy=pol, action="auto_next",
                    current_index=int(current_index), next_index=nxt,
                    needs_operator=False, swap_from_pvw=swap,
                    loop_mode=str(loop_mode), reason="auto_next",
                    manual_hold=bool(manual_hold))
            elif pol == POLICY_NEWS_CUE:
                # 뉴스 큐시트: PVW 에만 다음 항목을 대기, 자동 송출 없음
                decision = TransitionDecision(
                    policy=pol, action="news_standby",
                    current_index=int(current_index), next_index=nxt,
                    needs_operator=True, swap_from_pvw=False,
                    loop_mode=str(loop_mode), reason="news_cue",
                    manual_hold=bool(manual_hold))
            elif manual_hold:
                decision = TransitionDecision(
                    policy=pol, action="hold_wait",
                    current_index=int(current_index), next_index=nxt,
                    needs_operator=True, swap_from_pvw=False,
                    loop_mode=str(loop_mode), reason="manual_hold",
                    manual_hold=True)
            else:
                decision = TransitionDecision(
                    policy=pol, action="standby_next",
                    current_index=int(current_index), next_index=nxt,
                    needs_operator=True, swap_from_pvw=swap,
                    loop_mode=str(loop_mode), reason="hold",
                    manual_hold=bool(manual_hold))

            self._last = decision
            self._counters["decided"] += 1
            if publish:
                self._publish(decision)
            return decision

    def last_decision(self):
        with self.lock:
            return self._last.to_dict() if self._last is not None else None

    def snapshot(self):
        with self.lock:
            return {
                "last": self.last_decision(),
                "counters": dict(self._counters),
                "actions": list(TRANSITION_ACTIONS),
                "timestamp": time.monotonic(),
            }

    def _publish(self, decision):
        if self.event_bus is None:
            return None
        return self.event_bus.publish(
            EVENT_TRANSITION_DECIDED, engine="playback",
            state=decision.action, item_id="",
            decision=decision.to_dict())


__all__ = [
    "TransitionManager",
    "TransitionDecision",
    "TRANSITION_ACTIONS",
    "EVENT_TRANSITION_DECIDED",
]
