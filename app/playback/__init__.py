"""Playback Engine 패키지 — Phase 3 단일 재생 엔진 모듈.

- ``playlist.py``        : :class:`PlaylistManager` — 플레이리스트·뉴스 큐시트 데이터·항목 정책
- ``cue_manager.py``     : :class:`CueManager` — PVW 큐잉·A/B 슬롯 정책
- ``transition.py``      : :class:`TransitionManager` — HOLD·연속·뉴스 항목 전환 정책
- ``timeline.py``        : :class:`TimelineTracker` — 위치·길이·남은 시간(단조 시계)
- ``playout_engine.py``  : :class:`PlayoutEngine` — Core·재생 모듈 조율(단일 엔진)

뉴스 모드는 별도 엔진이 아니라 플레이리스트 데이터 + 항목 정책 + Scheduler +
TransitionManager 로 이 단일 엔진 위에서 처리한다.
"""
from .cue_manager import CueManager
from .playlist import (
    ITEM_POLICIES,
    POLICY_AUTO_NEXT,
    POLICY_HOLD,
    POLICY_LOOP,
    POLICY_NEWS_CUE,
    PlaylistManager,
)
from .playout_engine import NullPlayoutAdapter, PlayoutEngine
from .timeline import TimelineTracker
from .transition import TransitionDecision, TransitionManager

__all__ = [
    "PlaylistManager",
    "CueManager",
    "TransitionManager",
    "TransitionDecision",
    "TimelineTracker",
    "PlayoutEngine",
    "NullPlayoutAdapter",
    "ITEM_POLICIES",
    "POLICY_HOLD",
    "POLICY_AUTO_NEXT",
    "POLICY_LOOP",
    "POLICY_NEWS_CUE",
]
