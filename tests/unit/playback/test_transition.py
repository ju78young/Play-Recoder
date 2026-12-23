"""TransitionManager 단위 시험 — HOLD·연속·루프·뉴스 정책 전환 판단."""
from app.core.event_bus import EventBus
from app.playback.playlist import PlaylistManager
from app.playback.transition import (
    EVENT_TRANSITION_DECIDED,
    TRANSITION_ACTIONS,
    TransitionManager,
)


def _playlist(policies):
    items = []
    for i, pol in enumerate(policies):
        items.append({"path": f"/v/{i}.mp4", "item_policy": pol,
                      "duration": 3})
    return PlaylistManager(items)


def test_hold_policy_requires_operator_and_prefers_pvw():
    pl = _playlist(["hold", "hold"])
    tm = TransitionManager(EventBus(), playlist=pl)
    d = tm.decide(current_index=0, loop_mode="off", manual_hold=False,
                  pvw_index=1, pvw_ready=True)
    assert d.policy == "hold" and d.action == "standby_next"
    assert d.next_index == 1 and d.needs_operator is True
    assert d.swap_from_pvw is True
    # PVW 에 준비된 것이 없으면 직접 열어 첫 화면 대기
    d2 = tm.decide(current_index=0, loop_mode="off", manual_hold=False,
                   pvw_index=-1, pvw_ready=False)
    assert d2.action == "standby_next" and d2.swap_from_pvw is False


def test_hold_with_manual_hold_stays_on_end_frame():
    pl = _playlist(["hold", "hold"])
    tm = TransitionManager(playlist=pl)
    d = tm.decide(current_index=0, loop_mode="off", manual_hold=True,
                  pvw_index=1, pvw_ready=True)
    assert d.action == "hold_wait"
    assert d.needs_operator is True and d.swap_from_pvw is False
    assert d.manual_hold is True and d.next_index == 1


def test_auto_next_policy_runs_continuously():
    pl = _playlist(["auto_next", "hold"])
    tm = TransitionManager(playlist=pl)
    d = tm.decide(current_index=0, loop_mode="off", pvw_index=1, pvw_ready=True)
    assert d.action == "auto_next" and d.next_index == 1
    assert d.needs_operator is False and d.swap_from_pvw is True
    d2 = tm.decide(current_index=0, loop_mode="off", pvw_index=-1,
                   pvw_ready=False)
    assert d2.action == "auto_next" and d2.swap_from_pvw is False


def test_loop_policy_and_loop_modes():
    pl = _playlist(["loop", "auto_next", "hold"])
    tm = TransitionManager(playlist=pl)
    d = tm.decide(current_index=0)
    assert d.action == "loop_same" and d.next_index == 0
    assert d.needs_operator is False
    # 전체 한 파일 반복(loop_mode=one)은 정책과 무관하게 같은 항목 반복
    d = tm.decide(current_index=1, loop_mode="one")
    assert d.action == "loop_same" and d.next_index == 1
    # 전체 반복(all)은 끝 항목에서 처음으로 돈다
    d = tm.decide(current_index=2, loop_mode="all")
    assert d.action == "standby_next" and d.next_index == 0


def test_news_cue_policy_queues_pvw_only_and_waits_for_operator():
    pl = PlaylistManager(kind="news_cue", items=[
        {"path": "/n/1.mp4", "item_policy": "news_cue"},
        {"path": "/n/2.mp4", "item_policy": "news_cue"},
    ])
    tm = TransitionManager(playlist=pl)
    d = tm.decide(current_index=0, loop_mode="off", manual_hold=False,
                  pvw_index=-1, pvw_ready=False)
    assert d.policy == "news_cue" and d.action == "news_standby"
    assert d.next_index == 1 and d.needs_operator is True
    assert d.swap_from_pvw is False


def test_no_next_ends_with_hold_and_explicit_overrides():
    pl = _playlist(["auto_next", "hold"])
    tm = TransitionManager(playlist=pl)
    d = tm.decide(current_index=1, loop_mode="off")
    assert d.action == "end_hold" and d.next_index is None
    assert d.reason == "no_next"
    # 호출자가 정책·다음 항목을 직접 지정
    d2 = tm.decide(current_index=0, item={"item_policy": "hold"},
                   policy="auto_next", next_index=1)
    assert d2.action == "auto_next" and d2.next_index == 1
    # 알 수 없는 정책은 hold 로 해석
    d3 = tm.decide(current_index=0, policy="weird", next_index=1)
    assert d3.policy == "hold" and d3.action == "standby_next"


def test_decision_event_payload_and_snapshot():
    bus = EventBus()
    pl = _playlist(["hold", "auto_next"])
    tm = TransitionManager(bus, playlist=pl)
    d = tm.decide(current_index=0, pvw_index=1, pvw_ready=True)
    ev = [e for e in bus.history() if e["event"] == EVENT_TRANSITION_DECIDED]
    assert ev and ev[-1]["engine"] == "playback"
    assert ev[-1]["state"] == d.action
    assert ev[-1]["decision"]["next_index"] == 1
    assert d.to_dict()["action"] == "standby_next"
    snap = tm.snapshot()
    assert snap["last"]["action"] == "standby_next"
    assert snap["counters"]["decided"] == 1
    assert snap["actions"] == list(TRANSITION_ACTIONS)
    assert tm.last_decision()["policy"] == "hold"
