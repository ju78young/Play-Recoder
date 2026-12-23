"""PlaylistManager 단위 시험 — 정규화·호환·탐색·순서·항목 정책·뉴스 큐시트."""
import json

from app.core.event_bus import EventBus
from app.playback.playlist import (
    EVENT_ITEM_POLICY_CHANGED,
    ITEM_POLICIES,
    KIND_NEWS_CUE,
    POLICY_AUTO_NEXT,
    POLICY_HOLD,
    POLICY_LOOP,
    POLICY_NEWS_CUE,
    PlaylistManager,
    clean_trim,
    normalize_item,
    policy_from_item,
)


def test_normalize_legacy_item_fields_and_policies():
    items = [
        {"path": "/v/a.mp4", "name": "a.mp4", "duration": 10, "endAction": "next"},
        {"path": "/v/b.mp4", "stopAfter": True, "duration": 8},
        {"path": "/v/c.mp4", "loop": True},
        {"path": "/v/d.mp4", "item_policy": "news_cue"},
        {"path": "/v/e.mp4", "excluded": True},
        {"path": "/v/f.mp4", "duration": 10, "trimStart": 1, "trimEnd": 11},
        {"path": "/v/g.mp4", "duration": 10, "trimStart": 2, "trimEnd": 6},
        {"source": "hyperdeck1", "clip": "Live", "name": "하이퍼덱 1"},
        {"name": "경로 없음"},
    ]
    pl = PlaylistManager(items)
    assert len(pl) == 8                      # 경로·실시간 소스 없는 항목은 제외
    by_name = {it["name"]: it for it in pl.items}
    assert by_name["a.mp4"]["item_policy"] == POLICY_AUTO_NEXT
    assert by_name["a.mp4"]["endAction"] == "next"
    assert by_name["a.mp4"]["stopAfter"] is False
    assert by_name["b.mp4"]["item_policy"] == POLICY_HOLD
    assert by_name["b.mp4"]["stopAfter"] is True
    assert by_name["c.mp4"]["item_policy"] == POLICY_LOOP
    assert by_name["c.mp4"]["loop"] is True
    assert by_name["d.mp4"]["item_policy"] == POLICY_NEWS_CUE
    assert by_name["d.mp4"]["stopAfter"] is True
    assert by_name["e.mp4"]["excluded"] is True
    # 구간 정리: 파일 끝과 같으면 전체 재생(None), 중간이면 유지
    assert by_name["f.mp4"]["trimStart"] == 1.0
    assert by_name["f.mp4"]["trimEnd"] is None
    assert by_name["g.mp4"]["trimEnd"] == 6.0
    # 실시간 소스 항목
    live = [it for it in pl.items if it["source"] == "hyperdeck1"][0]
    assert live["target"] == "Live"
    assert live["path"] == ""
    # 기본 id/title 보존
    assert by_name["a.mp4"]["id"] == "/v/a.mp4"
    assert by_name["a.mp4"]["title"] == "a.mp4"


def test_policy_derivation_aliases_and_string_paths():
    assert policy_from_item({"endAction": "next"}) == POLICY_AUTO_NEXT
    assert policy_from_item({"endAction": "next", "stopAfter": True}) == POLICY_HOLD
    assert policy_from_item({"loop": True}) == POLICY_LOOP
    assert policy_from_item({"policy": "news"}) == POLICY_NEWS_CUE
    assert policy_from_item({"type": "news"}) == POLICY_NEWS_CUE
    assert policy_from_item({}) == POLICY_HOLD
    pl = PlaylistManager(["/v/x.mp4", {"path": "/v/y.mp4", "policy": "auto"}])
    assert len(pl) == 2
    assert pl.items[0]["name"] == "x.mp4"
    assert pl.policy(1) == POLICY_AUTO_NEXT
    assert set(ITEM_POLICIES) == {"hold", "auto_next", "loop", "news_cue"}


def test_probe_fills_missing_duration():
    called = []
    def probe(path):
        called.append(path)
        return {"duration": 7.5}
    entry = normalize_item({"path": "/v/no-duration.mp4"}, probe=probe)
    assert entry["duration"] == 7.5
    assert called == ["/v/no-duration.mp4"]
    # 이미 있으면 probe 하지 않는다
    called.clear()
    entry = normalize_item({"path": "/v/has.mp4", "duration": 3}, probe=probe)
    assert entry["duration"] == 3 and called == []


def test_clean_trim_matches_server_rules():
    assert clean_trim(0, None, 10) == (0.0, None)
    assert clean_trim(-3, 0, 10) == (0.0, None)
    assert clean_trim(2, 1, 10) == (2.0, None)     # 끝 <= 시작 + 0.05 → 전체
    assert clean_trim(0, 11, 10) == (0.0, None)    # 파일 끝 근처 → 전체
    assert clean_trim(9.95, None, 10) == (9.9, None)


def test_playable_navigation_skips_excluded_and_wraps_on_loop_all():
    pl = PlaylistManager()
    pl.load([{"path": "/v/0.mp4"}, {"path": "/v/1.mp4", "excluded": True},
             {"path": "/v/2.mp4"}, {"path": "/v/3.mp4"}])
    assert pl.playable(0) is True
    assert pl.playable(1) is False
    assert pl.first_playable() == 0
    assert pl.next_playable(0) == 2
    assert pl.next_playable(2) == 3
    assert pl.next_playable(3) is None
    assert pl.prev_playable(2) == 0
    assert pl.prev_playable(0) is None
    assert pl.wrap_next(3, "off") is None
    assert pl.wrap_next(3, "all") == 0
    assert pl.wrap_next(0, "all") == 2


def test_select_move_insert_remove_and_current_tracking():
    bus = EventBus()
    pl = PlaylistManager([{"path": "/v/a.mp4"}, {"path": "/v/b.mp4"},
                          {"path": "/v/c.mp4"}, {"path": "/v/d.mp4"}],
                         event_bus=bus)
    assert pl.current == -1
    assert pl.select(1) is True
    assert pl.current == 1 and pl.item()["name"] == "b.mp4"
    assert pl.select(99) is False
    pl.items[2]["excluded"] = True
    assert pl.select(2) is False
    assert pl.select_next() == 3
    assert pl.current == 3
    assert pl.select_next() is None
    assert pl.select_prev() == 1
    assert pl.current == 1
    # b(현재)를 맨 뒤로 이동 → 현재 번호도 따라간다
    assert pl.move(1, 3) is True
    assert [it["name"] for it in pl.items] == ["a.mp4", "c.mp4", "d.mp4", "b.mp4"]
    assert pl.current == 3
    assert pl.move_up(3) is True
    assert [it["name"] for it in pl.items] == ["a.mp4", "c.mp4", "b.mp4", "d.mp4"]
    assert pl.current == 2
    assert pl.move_down(2) is True
    assert pl.current == 3
    assert pl.move(0, 99) is False
    # insert/remove
    assert pl.insert(0, {"path": "/v/x.mp4"}) is True
    assert pl.items[0]["name"] == "x.mp4"
    assert pl.current == 4                       # 현재 항목이 뒤로 밀림
    assert pl.remove(0) is True
    assert pl.current == 3
    assert pl.remove(99) is False
    assert pl.remove(3) is True
    assert pl.current == -1


def test_item_policies_update_legacy_fields_and_emit_events():
    bus = EventBus()
    pl = PlaylistManager([{"path": "/v/a.mp4"}, {"path": "/v/b.mp4"}],
                         event_bus=bus)
    assert pl.set_policy(0, "loop") is True
    it = pl.get(0)
    assert it["item_policy"] == POLICY_LOOP and it["loop"] is True
    assert it["endAction"] == "hold" and it["stopAfter"] is False
    assert pl.set_policy(0, "auto_next") is True
    it = pl.get(0)
    assert it["item_policy"] == POLICY_AUTO_NEXT and it["loop"] is False
    assert it["endAction"] == "next" and it["stopAfter"] is False
    assert pl.set_policy(0, "news_cue") is True
    it = pl.get(0)
    assert it["item_policy"] == POLICY_NEWS_CUE and it["stopAfter"] is True
    assert pl.set_policy(0, "hold") is True
    assert pl.policy(0) == POLICY_HOLD
    # 별칭·잘못된 값
    assert pl.set_policy(1, "auto") is True and pl.policy(1) == POLICY_AUTO_NEXT
    assert pl.set_policy(1, "nope") is False
    assert pl.set_policy(99, "hold") is False
    assert pl.set_all_policies("loop") == 2
    assert all(pl.policy(i) == POLICY_LOOP for i in range(2))
    events = [e for e in bus.history() if e["event"] == EVENT_ITEM_POLICY_CHANGED]
    assert events and any(e["policy"] == "loop" for e in events)
    assert events[-1]["engine"] == "playback"


def test_news_cue_sheet_kind_and_defaults():
    pl = PlaylistManager(kind="news_cue",
                         items=[{"path": "/news/1.mp4", "duration": 30},
                                {"path": "/news/2.mp4", "endAction": "next"},
                                {"path": "/news/3.mp4", "item_policy": "hold"}])
    assert pl.kind == KIND_NEWS_CUE
    assert pl.policy(0) == POLICY_NEWS_CUE      # 큐시트 기본 정책
    assert pl.policy(1) == POLICY_AUTO_NEXT
    assert pl.policy(2) == POLICY_HOLD
    snap = pl.snapshot()
    assert snap["kind"] == KIND_NEWS_CUE
    assert snap["count"] == 3
    assert snap["policies"] == {"news_cue": 1, "auto_next": 1, "hold": 1}
    assert snap["current_item"] is None
    # 할 수 있는 경우도 큐시트 kind 기본값 반영
    assert PlaylistManager(kind="news").kind == KIND_NEWS_CUE


def test_save_and_load_compatible_with_legacy_playlist_format():
    pl = PlaylistManager([{"path": "/v/a.mp4", "duration": 5,
                           "item_policy": "auto_next"},
                          {"path": "/v/b.mp4", "item_policy": "news_cue"}],
                         name="아침 뉴스")
    data = pl.to_save_dict()
    assert set(("name", "paths", "items")) <= set(data)
    assert data["name"] == "아침 뉴스"
    assert data["paths"] == ["/v/a.mp4", "/v/b.mp4"]
    json.dumps(data, ensure_ascii=False)        # 저장 파일 형식은 JSON 직렬화 가능

    pl2 = PlaylistManager()
    assert pl2.load_saved(data) == 2
    assert pl2.name == "아침 뉴스"
    assert pl2.policy(0) == POLICY_AUTO_NEXT
    assert pl2.policy(1) == POLICY_NEWS_CUE

    # 옛 형식(paths 만 있는 파일)
    pl3 = PlaylistManager()
    assert pl3.load_saved({"name": "옛 목록",
                           "paths": ["/v/a.mp4", "/v/b.mp4"]}) == 2
    assert pl3.policy(0) == POLICY_HOLD
    assert pl3.to_save_dict()["paths"] == ["/v/a.mp4", "/v/b.mp4"]
    assert pl3.load_saved({}) == 0
    assert pl3.load_saved("bad") == 0
