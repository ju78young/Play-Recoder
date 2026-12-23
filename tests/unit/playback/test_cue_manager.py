"""CueManager 단위 시험 — PVW 큐잉·토큰·A/B 슬롯·TAKE·어댑터 위임."""
from app.core.event_bus import EventBus
from app.playback.cue_manager import (
    EVENT_CUE_FAILED,
    EVENT_CUE_READY,
    EVENT_CUE_REQUESTED,
    EVENT_TAKE_EXECUTED,
    CueManager,
)


class FakeAdapter:
    def __init__(self):
        self.cue_result = (True, "cued")
        self.take_result = (True, "taken")
        self.cue_calls = []
        self.take_calls = []

    def cue(self, index):
        self.cue_calls.append(index)
        return self.cue_result

    def take(self, index):
        self.take_calls.append(index)
        return self.take_result


def test_cue_ready_take_swaps_ab_slots():
    bus = EventBus()
    adapter = FakeAdapter()
    cm = CueManager(bus, adapter=adapter)
    snap = cm.snapshot()
    assert snap["pgm_slot"] == "A" and snap["pvw_slot"] == "B"
    assert snap["pvw_index"] == -1 and snap["pvw_ready"] is False

    res = cm.cue(1, current_pgm=0, pgm_playing=True)
    assert res["ok"] is True and res["status"] == "pending"
    assert res["token"] == 1
    assert adapter.cue_calls == [1]
    assert cm.pvw_pending is True and cm.pvw_ready is False
    # 같은 항목을 또 큐잉하면 중복 작업 없이 기존 상태 안내
    res2 = cm.cue(1, current_pgm=0, pgm_playing=True)
    assert res2["status"] == "already_pending"
    assert adapter.cue_calls == [1]

    ready = cm.mark_ready(1, token=1)
    assert ready["ok"] is True and ready["status"] == "ready"
    assert cm.pvw_ready is True and cm.pvw_pending is False
    assert cm.cue(1, current_pgm=0, pgm_playing=True)["status"] == "already_ready"

    taken = cm.take()
    assert taken["ok"] is True and taken["index"] == 1
    assert taken["previous_pgm_slot"] == "A"
    assert taken["pgm_slot"] == "B"
    assert adapter.take_calls == [1]
    snap = cm.snapshot()
    assert snap["pgm_slot"] == "B" and snap["pvw_slot"] == "A"
    assert snap["slots"]["A"]["role"] == "pvw"
    assert snap["slots"]["B"]["role"] == "pgm"
    assert snap["pvw_index"] == -1 and snap["pvw_ready"] is False
    assert snap["counters"]["take"] == 1

    # 준비되지 않은 상태에서 TAKE 는 거부(슬롯 변경 없음)
    bad = cm.take()
    assert bad["ok"] is False and bad["reason"] == "pvw_not_ready"
    assert cm.pgm_slot == "B"

    hist = bus.history()
    for event in (EVENT_CUE_REQUESTED, EVENT_CUE_READY, EVENT_TAKE_EXECUTED):
        assert any(e["event"] == event and e["engine"] == "playback"
                   for e in hist)
    take_ev = [e for e in hist if e["event"] == EVENT_TAKE_EXECUTED][-1]
    assert take_ev["pgm_slot"] == "B" and take_ev["previous_pgm_slot"] == "A"


def test_pvw_cannot_cue_same_item_as_playing_pgm():
    cm = CueManager()
    res = cm.cue(0, current_pgm=0, pgm_playing=True)
    assert res["ok"] is False and res["reason"] == "same_as_pgm"
    assert cm.pvw_index == -1 and cm.pvw_pending is False
    # PGM 이 멈춰 있으면(재생 중 아님) 허용된다(기존 cue_pvw 규칙과 동일)
    res = cm.cue(0, current_pgm=0, pgm_playing=False)
    assert res["ok"] is True
    # 다른 항목이면 언제나 허용
    cm2 = CueManager()
    assert cm2.cue(1, current_pgm=0, pgm_playing=True)["ok"] is True


def test_stale_token_results_are_discarded():
    cm = CueManager()
    r1 = cm.cue(1)
    assert r1["token"] == 1
    r2 = cm.cue(2)                       # 새 큐잉 → 이전 작업 토큰 무효
    assert r2["token"] == 2
    stale = cm.mark_ready(1, token=1)    # 늦게 도착한 이전 결과
    assert stale["ok"] is False and stale["reason"] == "stale_cue"
    assert cm.pvw_index == 2 and cm.pvw_ready is False and cm.pvw_pending is True
    changed = cm.mark_ready(1, token=2)  # 토큰은 맞지만 항목이 바뀜
    assert changed["ok"] is False and changed["reason"] == "index_changed"
    ok = cm.mark_ready(2, token=2)
    assert ok["ok"] is True and cm.pvw_ready is True
    assert cm.snapshot()["counters"]["cue_stale"] == 2
    # cue(generation=...) 도 같은 토큰 규칙
    stale_cue = cm.cue(3, generation=1)
    assert stale_cue["ok"] is False and stale_cue["reason"] == "stale_cue"
    # take(generation=...) 도 낡은 토큰 거부
    assert cm.take(generation=1)["ok"] is False


def test_adapter_failure_blocks_cue_and_take_without_state_change():
    adapter = FakeAdapter()
    cm = CueManager(adapter=adapter)
    adapter.cue_result = (False, "decoder busy")
    res = cm.cue(1)
    assert res["ok"] is False and res["status"] == "failed"
    assert res["reason"] == "decoder busy"
    assert cm.pvw_pending is False and cm.pvw_ready is False
    assert cm.pvw_error == "decoder busy"
    assert any(e["event"] == EVENT_CUE_FAILED for e in cm.event_bus.history())

    adapter.cue_result = (True, "cued")
    assert cm.cue(2)["ok"] is True
    cm.mark_ready(2, token=cm._token)
    slot_before = cm.pgm_slot
    adapter.take_result = (False, "take failed")
    taken = cm.take()
    assert taken["ok"] is False and taken["reason"] == "take failed"
    assert cm.pgm_slot == slot_before    # 슬롯 교체 없음
    assert cm.pvw_index == 2 and cm.pvw_ready is True
    assert cm.snapshot()["counters"]["take_rejected"] == 1


def test_fail_clear_sync_and_snapshot():
    cm = CueManager()
    assert cm.cue(5)["ok"] is True
    tok = cm._token
    res = cm.fail(5, "ffprobe failed", token=tok)
    assert res["ok"] is True
    assert cm.pvw_ready is False and cm.pvw_pending is False
    assert cm.pvw_error == "ffprobe failed"
    # 낡은 토큰의 fail 은 무시
    assert cm.fail(5, "late", token=tok - 1)["ok"] is False

    cm.clear()
    assert cm.pvw_index == -1 and cm.pvw_error == ""
    # clear 이후 이전 토큰 결과는 폐기
    assert cm.mark_ready(5, token=tok)["reason"] == "stale_cue"

    # 기존 ProgramPlayer 상태 동기화(읽기 전용 비춤)
    snap = cm.sync_from_status(pvw_index=3, pvw_ready=True, pvw_pending=False,
                               pvw_error="")
    assert snap["pvw_index"] == 3 and snap["pvw_ready"] is True
    snap = cm.snapshot()
    for key in ("active_slot", "pgm_slot", "pvw_slot", "slots", "pvw_index",
                "pvw_ready", "pvw_pending", "pvw_error", "token",
                "generation", "counters", "timestamp"):
        assert key in snap
