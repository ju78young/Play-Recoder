"""Playlist Manager — 플레이리스트·뉴스 큐시트 데이터 모델 (Phase 3).

뉴스 모드는 별도 재생 엔진이 아니다. **뉴스 큐시트 = 플레이리스트 데이터 +
항목 정책(Item Policy)** 이며, 같은 재생 엔진(:class:`PlayoutEngine`) 위에서
:class:`~app.playback.transition.TransitionManager` 와
:class:`~app.core.scheduler.Scheduler` 가 해석한다.

항목 정책(``item_policy``)
--------------------------
- ``hold``      : 항목 끝에서 다음 항목 첫 화면을 대기(기존 기본 Hold)
- ``auto_next`` : 항목 끝에서 다음 항목을 자동 연속 재생(기존 endAction=next)
- ``loop``      : 같은 항목을 반복(기존 항목 loop 플래그)
- ``news_cue``  : 뉴스 큐시트 항목 — 끝나면 다음 뉴스 항목을 PVW 에만 큐잉하고
                  운영자 TAKE/PLAY 를 기다린다(자동 송출 금지)

기존 ``/api/playlist/*`` 저장 형식(``{"name","paths","items"}``)과 항목 필드
(``path``, ``name``, ``source``, ``clip``, ``duration``, ``trimStart``,
``trimEnd``, ``stopAfter``, ``endAction``, ``loop``, ``excluded``)를 그대로
보존한다.
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

from ..core.event_bus import EventBus

# 항목 정책
POLICY_HOLD = "hold"
POLICY_AUTO_NEXT = "auto_next"
POLICY_LOOP = "loop"
POLICY_NEWS_CUE = "news_cue"
ITEM_POLICIES = (POLICY_HOLD, POLICY_AUTO_NEXT, POLICY_LOOP, POLICY_NEWS_CUE)
DEFAULT_POLICY = POLICY_HOLD

# 서버 LIVE_SOURCES 와 동일(하이퍼덱 1 SDI 실시간 입력)
LIVE_SOURCES = ("hyperdeck1",)

# 플레이리스트 종류
KIND_PLAYLIST = "playlist"
KIND_NEWS_CUE = "news_cue"

EVENT_PLAYLIST_LOADED = "PLAYLIST_LOADED"
EVENT_PLAYLIST_CHANGED = "PLAYLIST_CHANGED"
EVENT_PLAYLIST_SELECTED = "PLAYLIST_SELECTED"
EVENT_ITEM_POLICY_CHANGED = "ITEM_POLICY_CHANGED"

_POLICY_ALIASES = {
    "hold": POLICY_HOLD,
    "stop": POLICY_HOLD,
    "stop_after": POLICY_HOLD,
    "manual": POLICY_HOLD,
    "auto_next": POLICY_AUTO_NEXT,
    "auto": POLICY_AUTO_NEXT,
    "next": POLICY_AUTO_NEXT,
    "continue": POLICY_AUTO_NEXT,
    "loop": POLICY_LOOP,
    "repeat": POLICY_LOOP,
    "news_cue": POLICY_NEWS_CUE,
    "news": POLICY_NEWS_CUE,
    "cue": POLICY_NEWS_CUE,
    "cue_sheet": POLICY_NEWS_CUE,
}


def is_live_item(item):
    return bool(item and str(item.get("source") or "") in LIVE_SOURCES)


def clean_trim(start, end, duration):
    """구간 시작/끝(초)을 파일 길이 안으로 정리. 전체 재생이면 (0, None).

    기존 ``server.clean_trim`` 과 같은 규칙이다.
    """
    try:
        start = max(0.0, float(start or 0))
    except (TypeError, ValueError):
        start = 0.0
    try:
        end = float(end) if end not in (None, "") else None
    except (TypeError, ValueError):
        end = None
    if duration:
        start = min(start, max(0.0, duration - 0.1))
        if end is not None:
            end = min(end, duration)
    if end is not None and end <= start + 0.05:
        end = None
    if start <= 0.01:
        start = 0.0
    if end is not None and duration and end >= duration - 0.01:
        end = None
    return start, end


def coerce_policy(value):
    """정책 문자열을 표준 이름으로 바꾼다. 모르면 None."""
    if value is None:
        return None
    key = str(value).strip().lower().replace("-", "_").replace(" ", "_")
    return _POLICY_ALIASES.get(key)


def policy_from_item(raw):
    """항목 dict 에서 항목 정책(``item_policy``)을 읽거나 기존 필드로부터 유도한다."""
    if not isinstance(raw, dict):
        return DEFAULT_POLICY
    for key in ("item_policy", "itemPolicy", "policy"):
        pol = coerce_policy(raw.get(key))
        if pol is not None:
            return pol
    if bool(raw.get("loop")):
        return POLICY_LOOP
    if bool(raw.get("news_cue")) or bool(raw.get("newsCue")) \
            or str(raw.get("type") or "").lower() in ("news", "news_cue"):
        return POLICY_NEWS_CUE
    ea = str(raw.get("endAction") or "").strip().lower()
    if ea in ("next", "auto_next", "auto") and not raw.get("stopAfter"):
        return POLICY_AUTO_NEXT
    if raw.get("stopAfter"):
        return POLICY_HOLD
    return DEFAULT_POLICY


def apply_policy_fields(entry, policy):
    """정책에 맞춰 기존 호환 필드(loop/stopAfter/endAction)를 함께 맞춘다."""
    entry["item_policy"] = policy
    if policy == POLICY_LOOP:
        entry["loop"] = True
        entry["stopAfter"] = False
        entry["endAction"] = "hold"
    elif policy == POLICY_AUTO_NEXT:
        entry["loop"] = False
        entry["stopAfter"] = False
        entry["endAction"] = "next"
    elif policy == POLICY_NEWS_CUE:
        entry["loop"] = False
        entry["stopAfter"] = True
        entry["endAction"] = "hold"
    else:  # hold
        entry["loop"] = False
        entry["stopAfter"] = True
        entry["endAction"] = "hold"
    return entry


def normalize_item(raw, *, probe=None, kind=KIND_PLAYLIST):
    """기존 재생 항목 dict(또는 문자열 경로)를 정규화한다.

    ``server.ProgramPlayer.load`` 의 항목 정규화와 호환되는 필드를 만들고
    ``item_policy`` 를 채운다. 경로가 없는 항목(실시간 소스 제외)은 None 을
    돌려준다.
    """
    if isinstance(raw, str):
        raw = {"path": raw}
    if not isinstance(raw, dict):
        return None
    path = str(raw.get("path") or "")
    source = str(raw.get("source") or "")
    if not path and source not in LIVE_SOURCES:
        return None
    try:
        duration = float(raw.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if not duration and path and callable(probe):
        try:
            info = probe(path) or {}
            duration = float(info.get("duration") or 0)
        except Exception:
            duration = 0.0
    try:
        trim_start = float(raw.get("trimStart") or 0)
    except (TypeError, ValueError):
        trim_start = 0.0
    trim_end = raw.get("trimEnd")
    if trim_end in (None, ""):
        trim_end = None
    else:
        try:
            trim_end = float(trim_end)
        except (TypeError, ValueError):
            trim_end = None
    trim_start, trim_end = clean_trim(trim_start, trim_end, duration)
    news_hint = (str(raw.get("type") or "").lower() in ("news", "news_cue")
                 or bool(raw.get("news_cue")) or kind == KIND_NEWS_CUE)
    if news_hint and not any(k in raw for k in
                             ("item_policy", "itemPolicy", "policy", "loop",
                              "endAction", "stopAfter")):
        policy = POLICY_NEWS_CUE
    else:
        policy = policy_from_item(raw)
    ea = str(raw.get("endAction") or "").strip().lower()
    stop_after = bool(raw.get("stopAfter")) or ea == "hold"
    if policy == POLICY_AUTO_NEXT:
        stop_after = False
        ea = "next"
    elif policy in (POLICY_HOLD, POLICY_NEWS_CUE):
        stop_after = bool(raw.get("stopAfter")) or ea == "hold" \
            or policy == POLICY_NEWS_CUE
        ea = "hold"
    elif policy == POLICY_LOOP:
        ea = ea or "hold"
    entry = {
        "id": str(raw.get("id") or path or source),
        "title": raw.get("title") or raw.get("name") or (
            Path(path).name if path else source),
        "target": (str(raw.get("clip") or raw.get("name") or "")
                   if source in LIVE_SOURCES else path),
        "path": path,
        "name": (raw.get("name") or (Path(path).name if path else source)),
        "source": source,
        "clip": str(raw.get("clip") or raw.get("name") or ""),
        "duration": duration,
        "trimStart": trim_start,
        "trimEnd": trim_end,
        "stopAfter": stop_after,
        "endAction": "next" if ea == "next" and not stop_after else "hold",
        "loop": bool(raw.get("loop")) if policy == POLICY_LOOP else False,
        "excluded": bool(raw.get("excluded")),
        "item_policy": policy,
    }
    if policy == POLICY_LOOP:
        entry["loop"] = True
    if policy == POLICY_NEWS_CUE:
        entry["stopAfter"] = True
    return entry


class PlaylistManager:
    """플레이리스트/뉴스 큐시트의 데이터 모델·순서·항목 정책 관리자."""

    def __init__(self, items=None, *, kind=KIND_PLAYLIST, name="",
                 event_bus=None, probe=None):
        k = str(kind or KIND_PLAYLIST).strip().lower()
        self.kind = KIND_NEWS_CUE if k in ("news", "news_cue", "cue",
                                           "cue_sheet", "cuesheet") else KIND_PLAYLIST
        self.name = str(name or "")
        self.event_bus = event_bus if event_bus is not None else EventBus()
        self._probe = probe
        self.lock = threading.RLock()
        self._items = []
        self.current = -1
        self._generation = 0
        if items:
            self.load(items)

    # ---- 기본 조회 -----------------------------------------------------
    @property
    def items(self):
        return self._items

    def __len__(self):
        return len(self._items)

    def get(self, index):
        with self.lock:
            if 0 <= index < len(self._items):
                return self._items[index]
            return None

    def item(self, index=None):
        with self.lock:
            idx = self.current if index is None else index
            return self.get(idx)

    def playable(self, index):
        with self.lock:
            if not (0 <= index < len(self._items)):
                return False
            return not self._items[index].get("excluded")

    # 기존 ProgramPlayer 와 같은 이름의 탐색 도우미
    def first_playable(self):
        with self.lock:
            for i in range(len(self._items)):
                if self.playable(i):
                    return i
            return None

    def next_playable(self, frm):
        with self.lock:
            for i in range(frm + 1, len(self._items)):
                if self.playable(i):
                    return i
            return None

    def prev_playable(self, frm):
        with self.lock:
            for i in range(min(frm - 1, len(self._items) - 1), -1, -1):
                if self.playable(i):
                    return i
            return None

    def wrap_next(self, frm, loop_mode="off"):
        """다음 재생 항목. ``loop_mode='all'`` 이면 끝에서 처음으로 돈다."""
        with self.lock:
            nxt = self.next_playable(frm)
            if nxt is None and loop_mode == "all":
                first = self.first_playable()
                if first is not None and first != frm:
                    return first
            return nxt

    # ---- 로드·저장 -----------------------------------------------------
    def load(self, items, current=None):
        """항목 목록을 정규화해 올린다. 정규화 후 개수를 돌려준다."""
        clean = []
        for raw in items or []:
            entry = normalize_item(raw, probe=self._probe, kind=self.kind)
            if entry is not None:
                clean.append(entry)
        with self.lock:
            old_current = self.current
            old_path = (self._items[old_current]["path"]
                        if 0 <= old_current < len(self._items) else None)
            self._items = clean
            idx = -1
            if current is not None:
                try:
                    idx = int(current)
                except (TypeError, ValueError):
                    idx = -1
            if 0 <= idx < len(clean):
                self.current = idx
            elif 0 <= old_current < len(clean) \
                    and clean[old_current]["path"] == old_path:
                self.current = old_current
            else:
                self.current = -1
            self._generation += 1
            self._publish(EVENT_PLAYLIST_LOADED, "loaded", item_id="",
                          count=len(clean), generation=self._generation)
        return len(clean)

    def load_saved(self, data):
        """저장 파일 형식(``items`` 우선, 옛 ``paths`` 도 허용)을 읽는다."""
        if not isinstance(data, dict):
            return 0
        if data.get("name"):
            self.name = str(data.get("name"))
        if data.get("kind"):
            k = str(data.get("kind")).lower()
            if k in ("news", "news_cue", "cue_sheet"):
                self.kind = KIND_NEWS_CUE
        entries = data.get("items") or data.get("paths", [])
        return self.load(entries)

    def to_save_dict(self):
        """기존 ``/api/playlist/save`` 파일 형식과 호환되는 dict."""
        with self.lock:
            items = [dict(it) for it in self._items]
            return {
                "name": self.name,
                "paths": [it.get("path", "") for it in items],
                "items": items,
            }

    # ---- 선택·순서 -----------------------------------------------------
    def select(self, index):
        """현재 항목을 고른다. 재생 제외 항목·범위 밖은 False."""
        with self.lock:
            if not (0 <= index < len(self._items)):
                return False
            if self._items[index].get("excluded"):
                return False
            self.current = int(index)
            self._publish(EVENT_PLAYLIST_SELECTED, "selected",
                          item_id=self._items[index].get("id", ""),
                          index=self.current)
            return True

    def select_next(self, loop_mode="off"):
        with self.lock:
            nxt = self.wrap_next(self.current if self.current >= 0 else -1,
                                 loop_mode)
            if nxt is None:
                return None
            self.select(nxt)
            return nxt

    def select_prev(self):
        with self.lock:
            prv = self.prev_playable(self.current)
            if prv is None:
                return None
            self.select(prv)
            return prv

    def move(self, from_index, to_index):
        """항목을 다른 자리로 옮긴다(현재 선택 항목 번호도 따라간다)."""
        with self.lock:
            n = len(self._items)
            if not (0 <= from_index < n) or not (0 <= to_index < n):
                return False
            if from_index == to_index:
                return True
            item = self._items.pop(from_index)
            self._items.insert(to_index, item)
            if self.current == from_index:
                self.current = to_index
            elif from_index < self.current <= to_index:
                self.current -= 1
            elif to_index <= self.current < from_index:
                self.current += 1
            self._changed()
            return True

    def move_up(self, index):
        return self.move(index, index - 1)

    def move_down(self, index):
        return self.move(index, index + 1)

    def insert(self, index, raw):
        entry = normalize_item(raw, probe=self._probe, kind=self.kind)
        if entry is None:
            return False
        with self.lock:
            n = len(self._items)
            pos = max(0, min(n, int(index)))
            self._items.insert(pos, entry)
            if self.current >= pos:
                self.current += 1
            self._changed()
            return True

    def remove(self, index):
        with self.lock:
            if not (0 <= index < len(self._items)):
                return False
            self._items.pop(index)
            if index == self.current:
                self.current = -1
            elif index < self.current:
                self.current -= 1
            self._changed()
            return True

    # ---- 항목 정책 -----------------------------------------------------
    def policy(self, index):
        with self.lock:
            item = self.get(index)
            if item is None:
                return DEFAULT_POLICY
            return str(item.get("item_policy") or policy_from_item(item))

    def set_policy(self, index, policy):
        """항목 정책을 바꾸고 기존 호환 필드(loop/endAction/stopAfter)도 맞춘다."""
        pol = coerce_policy(policy)
        if pol is None:
            return False
        with self.lock:
            item = self.get(index)
            if item is None:
                return False
            apply_policy_fields(item, pol)
            self._changed()
            self._publish(EVENT_ITEM_POLICY_CHANGED, "policy_changed",
                          item_id=item.get("id", ""), index=int(index),
                          policy=pol)
            return True

    def set_all_policies(self, policy):
        pol = coerce_policy(policy)
        if pol is None:
            return 0
        with self.lock:
            n = 0
            for i in range(len(self._items)):
                apply_policy_fields(self._items[i], pol)
                n += 1
            if n:
                self._changed()
            return n

    # ---- 요약·스냅샷 ---------------------------------------------------
    def snapshot(self, include_items=True):
        with self.lock:
            policies = {}
            for it in self._items:
                pol = str(it.get("item_policy") or DEFAULT_POLICY)
                policies[pol] = policies.get(pol, 0) + 1
            cur = (dict(self._items[self.current])
                   if 0 <= self.current < len(self._items) else None)
            snap = {
                "kind": self.kind,
                "name": self.name,
                "count": len(self._items),
                "playable": sum(1 for i in range(len(self._items))
                                if self.playable(i)),
                "current": self.current,
                "current_item": cur,
                "policies": policies,
                "generation": self._generation,
            }
            if include_items:
                snap["items"] = [dict(it) for it in self._items]
            return snap

    # ---- 내부 -----------------------------------------------------------
    def _changed(self):
        self._generation += 1
        self._publish(EVENT_PLAYLIST_CHANGED, "changed", item_id="",
                      generation=self._generation)

    def _publish(self, event, state, **fields):
        if self.event_bus is None:
            return None
        fields.setdefault("item_id", "")
        return self.event_bus.publish(
            event, engine="playback", state=state,
            item_id=fields.pop("item_id"), timestamp=None, **fields)


__all__ = [
    "PlaylistManager",
    "ITEM_POLICIES",
    "POLICY_HOLD",
    "POLICY_AUTO_NEXT",
    "POLICY_LOOP",
    "POLICY_NEWS_CUE",
    "DEFAULT_POLICY",
    "KIND_PLAYLIST",
    "KIND_NEWS_CUE",
    "normalize_item",
    "policy_from_item",
    "apply_policy_fields",
    "coerce_policy",
    "clean_trim",
    "is_live_item",
    "LIVE_SOURCES",
    "EVENT_PLAYLIST_LOADED",
    "EVENT_PLAYLIST_CHANGED",
    "EVENT_PLAYLIST_SELECTED",
    "EVENT_ITEM_POLICY_CHANGED",
]
