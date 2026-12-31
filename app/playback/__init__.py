"""Playback Engine 패키지 — 단일 재생 엔진 모듈.

- ``playlist.py``        : :class:`PlaylistManager` — 플레이리스트·뉴스 큐시트 데이터·항목 정책
- ``cue_manager.py``     : :class:`CueManager` — PVW 큐잉·A/B 슬롯 정책
- ``timeline.py``        : :class:`TimelineTracker` — 위치·길이·남은 시간(단조 시계)
- ``playout_engine.py``  : :class:`PlayoutEngine` — Core·재생 모듈 조율(단일 엔진)

v2.4.3: 관찰 전용이던 Phase 3 항목 전환 정책(transition.py)·예약 스케줄러
(app/core/scheduler.py)를 삭제했다.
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

__all__ = [
    "PlaylistManager",
    "CueManager",
    "TimelineTracker",
    "PlayoutEngine",
    "NullPlayoutAdapter",
    "ITEM_POLICIES",
    "POLICY_HOLD",
    "POLICY_AUTO_NEXT",
    "POLICY_LOOP",
    "POLICY_NEWS_CUE",
]
